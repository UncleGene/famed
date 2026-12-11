"""Tests for famed.lowpass_imputation (no external tools are run)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from famed import lowpass_imputation
from famed.dna_sync import detect_dna_file
from famed.lowpass_imputation import (
    Concordance,
    ImputationInputs,
    LowpassImputationError,
    check_workdir_inputs,
    chromosome_commands,
    collect_target_rsids,
    concordance,
    gate_failures,
    impute_chromosome,
    provenance_header_lines,
    write_targets,
)


def _reference_db(tmp_path: Path) -> Path:
    path = tmp_path / "reference.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE cpic_allele_definitions (gene TEXT, allele_name TEXT, rsid TEXT,
                variant_allele TEXT);
            CREATE TABLE clinvar_variants (rsid TEXT PRIMARY KEY, gene TEXT);
            INSERT INTO cpic_allele_definitions VALUES
                ('GENE1', '*2', 'rs100', 'A'), ('GENE1', '*3', 'chr1:5', 'T');
            INSERT INTO clinvar_variants VALUES ('rs200', 'GENE2'), ('rs100', 'GENE1');
            """
        )
    return path


def _row(rsid: str, allele1: str, allele2: str) -> dict[str, object]:
    return {"rsid": rsid, "allele1": allele1, "allele2": allele2}


def test_collect_target_rsids_unions_reference_sites_and_extras(tmp_path: Path) -> None:
    targets = collect_target_rsids(_reference_db(tmp_path), ["rs300", "i5000"])
    assert targets == {"rs100", "rs200", "rs300"}

    out = tmp_path / "targets.txt"
    assert write_targets(out, targets) == 3
    assert out.read_text(encoding="utf-8") == "rs100\nrs200\nrs300\n"


def test_concordance_ignores_order_and_no_calls() -> None:
    imputed = [_row("rs1", "G", "A"), _row("rs2", "C", "C"), _row("rs3", "T", "T")]
    vendor = [_row("rs1", "A", "G"), _row("rs2", "C", "T"), _row("rs3", "-", "-")]

    result = concordance(imputed, vendor)

    assert (result.shared_sites, result.matching_sites) == (2, 1)
    assert (result.shared_heterozygous, result.matching_heterozygous) == (2, 1)
    assert result.rate == 0.5


def test_chromosome_commands_use_likelihood_mode(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)
    commands = chromosome_commands(inputs, "22", tmp_path / "work" / "chr22")
    beagle = next(command for command in commands if "beagle.jar" in command)

    assert "gl=" in beagle and "gt=" not in beagle
    assert "##idx##" in next(command for command in commands if "mpileup" in command)
    assert "FORMAT/GP" in commands[-2]
    assert commands[-1].startswith("mv -f")


def test_provenance_header_marks_imputed_grch37_without_paths(tmp_path: Path) -> None:
    lines = provenance_header_lines(
        alignment_name="sample.cram",
        alignment_sha256="0" * 64,
        panel_label="public panel",
        imputed_on="2000-01-01",
    )
    vcf = tmp_path / "imputed.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n"
        + "".join(f"{line}\n" for line in lines)
        + "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tdummy\n"
        + "1\t100\trs100\tA\tG\t.\tPASS\t.\tGT:GP\t0|1:0,1,0\n",
        encoding="utf-8",
    )

    detection = detect_dna_file(vcf)

    assert detection is not None
    assert detection.genome_build == "GRCh37"
    assert detection.source_kind == "imputed"
    assert not any("/" in line.split("=", 1)[1] for line in lines if "alignment" in line)


def test_gate_fails_on_heterozygous_concordance_alone() -> None:
    # Hard-call imputation's measured profile: fine overall, poor on heterozygotes.
    result = Concordance(
        shared_sites=1000, matching_sites=960, shared_heterozygous=100, matching_heterozygous=76
    )
    failures = gate_failures(result, min_overall=0.95, min_heterozygous=0.90)
    assert len(failures) == 1 and "heterozygous" in failures[0]


def test_gate_fails_without_shared_sites() -> None:
    assert gate_failures(Concordance(0, 0, 0, 0), min_overall=0.95, min_heterozygous=0.9)


def test_workdir_refuses_results_from_other_inputs(tmp_path: Path) -> None:
    check_workdir_inputs(tmp_path, "inputs-a")
    check_workdir_inputs(tmp_path, "inputs-a")
    with pytest.raises(LowpassImputationError):
        check_workdir_inputs(tmp_path, "inputs-b")


def _inputs(tmp_path: Path) -> ImputationInputs:
    return ImputationInputs(
        alignment=tmp_path / "sample.cram",
        alignment_index=tmp_path / "sample.crai",
        reference_fasta=tmp_path / "ref.fasta",
        panel_dir=tmp_path / "panel",
        map_dir=tmp_path / "maps",
        beagle_jar=tmp_path / "beagle.jar",
        java=Path("java"),
        workdir=tmp_path / "work",
        targets=tmp_path / "targets.txt",
    )


@pytest.mark.parametrize(
    ("beagle_log", "expect_beagle"),
    [
        (None, True),
        ("Window=1 Iteration=3\njava.lang.OutOfMemoryError\n", True),
        ("Total run time: 1 minute\nbeagle.jar (version 4.1) finished\n", False),
    ],
)
def test_impute_chromosome_resumes_only_after_finished_beagle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, beagle_log: str | None, expect_beagle: bool
) -> None:
    inputs = _inputs(tmp_path)
    work = inputs.workdir / "chr22"
    work.mkdir(parents=True)
    if beagle_log is not None:
        (work / "imputed.log").write_text(beagle_log, encoding="utf-8")
    seen: list[str] = []
    monkeypatch.setattr(
        lowpass_imputation, "_run_shell", lambda commands, log: seen.extend(commands)
    )

    impute_chromosome(inputs, "22")

    assert any("beagle.jar" in command for command in seen) is expect_beagle
    assert seen[-1].startswith("mv -f")


def test_chromosome_x_panel_is_made_diploid_for_beagle(tmp_path: Path) -> None:
    inputs = _inputs(tmp_path)

    x_panel = chromosome_commands(inputs, "X", tmp_path / "work" / "chrX")[0]
    autosome_panel = chromosome_commands(inputs, "22", tmp_path / "work" / "chr22")[0]

    assert "-f 2" in x_panel
    assert x_panel.index("norm") < x_panel.index("+fixploidy") < x_panel.index("annotate")
    assert "+fixploidy" not in autosome_panel
