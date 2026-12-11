"""Low-pass WGS alignment (CRAM/BAM) -> compact imputed VCF for DNA ingestion.

Low-pass sequencing (a few reads per position) misses many heterozygous calls,
so genotypes come from genotype likelihoods imputed against a public phased
reference panel (ADR-044). The result keeps only the rsIDs the vault uses
(reference-cache PGx and ClinVar sites plus caller-supplied extra sources),
each call with its genotype probabilities (FORMAT/GP), and becomes the retained
DNA source. The alignment itself is not retained.

External tools: ``bcftools``/``bgzip``/``tabix`` (htslib) and Java running
Beagle 4.1. Public inputs (GRCh37 reference FASTA, 1000 Genomes phase 3 panel
VCFs, PLINK genetic maps) are caller-supplied paths.
"""

from __future__ import annotations

import argparse
import shlex
import shutil
import sqlite3
import subprocess
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from famed.dna_sync import detect_provider, dna_file_checksum, parse_dna_variants

PANEL_MIN_MAF = 0.01
DEFAULT_REFERENCE_DB = Path("data/reference/famed-reference.db")
DEFAULT_CHROMOSOMES = (*(str(n) for n in range(1, 23)),)


class LowpassImputationError(RuntimeError):
    pass


@dataclass(frozen=True)
class ImputationInputs:
    alignment: Path
    alignment_index: Path
    reference_fasta: Path
    panel_dir: Path
    map_dir: Path
    beagle_jar: Path
    java: Path
    workdir: Path
    targets: Path
    threads: int = 1
    java_heap_gb: int = 3


def panel_vcf(panel_dir: Path, chromosome: str) -> Path:
    return panel_dir / f"chr{chromosome}.vcf.gz"


def genetic_map(map_dir: Path, chromosome: str) -> Path:
    return map_dir / f"plink.chr{chromosome}.GRCh37.map"


def collect_target_rsids(reference_db: Path, extra_rsids: Iterable[str] = ()) -> set[str]:
    """Return the rsIDs the vault interprets (CPIC allele and ClinVar sites) plus extras."""
    with sqlite3.connect(reference_db) as conn:
        rows = conn.execute(
            """
            SELECT rsid FROM cpic_allele_definitions WHERE rsid LIKE 'rs%'
            UNION
            SELECT rsid FROM clinvar_variants WHERE rsid LIKE 'rs%'
            """
        ).fetchall()
    targets = {str(row[0]) for row in rows}
    targets.update(rsid for rsid in extra_rsids if rsid.startswith("rs"))
    return targets


def write_targets(path: Path, rsids: Iterable[str]) -> int:
    ordered = sorted(set(rsids))
    path.write_text("".join(f"{rsid}\n" for rsid in ordered), encoding="utf-8")
    return len(ordered)


def _cmd(*args: str | Path) -> str:
    return " ".join(shlex.quote(str(arg)) for arg in args)


def _run_shell(commands: Sequence[str], *, log: Path) -> None:
    """Run each pipeline under ``bash -o pipefail``; output goes to *log*."""
    with log.open("a", encoding="utf-8") as fh:
        for command in commands:
            fh.write(f"$ {command}\n")
            fh.flush()
            result = subprocess.run(
                ["bash", "-o", "pipefail", "-c", command],
                stdout=fh,
                stderr=subprocess.STDOUT,
                check=False,
            )
            if result.returncode != 0:
                raise LowpassImputationError(f"step failed ({result.returncode}); see {log}")


def chromosome_commands(inputs: ImputationInputs, chromosome: str, work: Path) -> list[str]:
    """Shell pipelines for one chromosome, in order.

    1. Panel: biallelic panel SNPs whose rsID is a target and whose panel
       allele frequency is common (MAF >= 1%). Low-pass imputation cannot see
       rare variants; it would report them as confident reference calls from
       the population prior, so they stay unmeasured (ADR-044). chrX haploid
       male panel calls become homozygous diploid, as Beagle 4.1 requires.
    2. Likelihoods: pileup of the alignment at those sites. Sites without reads
       are dropped (Beagle 4.1 rejects rows without likelihoods).
    3. Beagle 4.1 in likelihood mode (``gl=``): phases and refines every site
       with calibrated genotype probabilities. Hard-call imputation was measured
       overconfident at low depth (ADR-044).
    4. Index Beagle's output, then keep common target sites with FORMAT GT:GP.
    """
    panel = work / "panel.vcf.gz"
    sites = work / "sites.tsv.gz"
    called = work / "called.bcf"
    likelihoods = work / "gl.vcf.gz"
    imputed_prefix = work / "imputed"
    return [
        _cmd(
            "bcftools",
            "view",
            "-m2",
            "-M2",
            "-v",
            "snps",
            "-i",
            _common_target_filter(inputs.targets),
            "-Ou",
            panel_vcf(inputs.panel_dir, chromosome),
        )
        + " | "
        + _cmd("bcftools", "norm", "-d", "exact", "-Ou")
        + " | "
        # The chrX panel stores male calls as haploid, which Beagle 4.1 rejects as
        # missing an allele; a hemizygous call is written as its homozygous pair.
        + (
            _cmd("bcftools", "+fixploidy", "-Ou", "-", "--", "-f", "2") + " | "
            if chromosome == "X"
            else ""
        )
        + _cmd("bcftools", "annotate", "-x", "INFO,^FORMAT/GT", "-Oz", "-o", panel),
        _cmd("bcftools", "index", "-t", "-f", panel),
        _cmd("bcftools", "query", "-f", r"%CHROM\t%POS\t%REF,%ALT\n", panel)
        + " | "
        + _cmd("bgzip", "-c")
        + " > "
        + shlex.quote(str(sites)),
        _cmd("tabix", "-f", "-s1", "-b2", "-e2", sites),
        _cmd(
            "bcftools",
            "mpileup",
            "-f",
            inputs.reference_fasta,
            "-r",
            chromosome,
            "-T",
            sites,
            "-I",
            "-a",
            "FORMAT/AD,FORMAT/DP",
            "-Ou",
            f"{inputs.alignment}##idx##{inputs.alignment_index}",
        )
        + " | "
        + _cmd("bcftools", "call", "-Aim", "-C", "alleles", "-T", sites, "-Ou")
        # Sites without reads carry no likelihoods, which Beagle rejects.
        + " | "
        + _cmd("bcftools", "view", "-i", "INFO/DP>0", "-Ob", "-o", called),
        _cmd("bcftools", "index", "-f", called),
        # annotate -a cannot read its input from a pipe.
        _cmd("bcftools", "annotate", "-a", panel, "-c", "ID", "-Oz", "-o", likelihoods, called),
        _cmd("bcftools", "index", "-t", "-f", likelihoods),
        _cmd(
            inputs.java,
            f"-Xmx{inputs.java_heap_gb}g",
            "-jar",
            inputs.beagle_jar,
            f"gl={likelihoods}",
            f"ref={panel}",
            f"map={genetic_map(inputs.map_dir, chromosome)}",
            f"out={imputed_prefix}",
            f"chrom={chromosome}",
            "gprobs=true",
            f"nthreads={inputs.threads}",
        ),
        *finish_commands(inputs, chromosome, work),
    ]


def _common_target_filter(targets: Path) -> str:
    return f"ID=@{targets} && INFO/AF>={PANEL_MIN_MAF} && INFO/AF<={1 - PANEL_MIN_MAF}"


def finish_commands(inputs: ImputationInputs, chromosome: str, work: Path) -> list[str]:
    """Index Beagle's output and keep common target sites with GT:GP.

    The site filter is recomputed from the original panel so a Beagle output
    produced from a wider marker set is filtered the same way.
    """
    imputed = work / "imputed.vcf.gz"
    common_sites = work / "common_sites.tsv.gz"
    result = work / "targets.vcf.gz"
    partial = work / "targets.partial.vcf.gz"
    return [
        _cmd("bcftools", "index", "-t", "-f", imputed),
        _cmd(
            "bcftools",
            "query",
            "-i",
            _common_target_filter(inputs.targets),
            "-f",
            r"%CHROM\t%POS\n",
            panel_vcf(inputs.panel_dir, chromosome),
        )
        + " | "
        + _cmd("bgzip", "-c")
        + " > "
        + shlex.quote(str(common_sites)),
        _cmd("tabix", "-f", "-s1", "-b2", "-e2", common_sites),
        _cmd("bcftools", "view", "-T", common_sites, "-Ou", imputed)
        + " | "
        + _cmd("bcftools", "annotate", "-x", "INFO,^FORMAT/GT,FORMAT/GP", "-Oz", "-o", partial),
        # Rename last so an interrupted run never leaves a result that looks finished.
        _cmd("mv", "-f", partial, result),
    ]


def impute_chromosome(inputs: ImputationInputs, chromosome: str) -> Path:
    """Impute one chromosome; reuse an existing per-chromosome result."""
    work = inputs.workdir / f"chr{chromosome}"
    work.mkdir(parents=True, exist_ok=True)
    result = work / "targets.vcf.gz"
    if result.exists():
        return result
    # Beagle is the expensive step: resume from its output when present.
    beagle_log = work / "imputed.log"
    if beagle_log.exists() and beagle_log.read_text(encoding="utf-8").rstrip().endswith("finished"):
        commands = finish_commands(inputs, chromosome, work)
    else:
        commands = chromosome_commands(inputs, chromosome, work)
    _run_shell(commands, log=work / "run.log")
    return result


def provenance_header_lines(
    *,
    alignment_name: str,
    alignment_sha256: str,
    panel_label: str,
    imputed_on: str,
) -> list[str]:
    """Header lines placed right after ``##fileformat`` so DNA detection sees them.

    ``reference=GRCh37`` drives build detection; ``famed_imputation`` marks the
    source as imputed. Paths are never written.
    """
    return [
        "##reference=GRCh37",
        "##famed_imputation=low-pass WGS genotype likelihoods imputed with Beagle 4.1",
        f"##famed_imputation_panel={panel_label}",
        f"##famed_source_alignment={alignment_name} sha256={alignment_sha256}",
        f"##famed_imputed_on={imputed_on}",
    ]


def merge_chromosomes(
    parts: Sequence[Path],
    output: Path,
    *,
    sample: str,
    header_lines: Sequence[str],
    log: Path,
) -> None:
    """Concatenate per-chromosome results, rename the sample, add provenance lines."""
    if not parts:
        raise LowpassImputationError("no chromosome results to merge")
    work = log.parent
    concatenated = work / "concat.vcf.gz"
    header = work / "header.txt"
    samples = work / "sample.txt"
    samples.write_text(f"{sample}\n", encoding="utf-8")
    _run_shell(
        [
            _cmd("bcftools", "concat", "-Oz", "-o", concatenated, *parts),
            _cmd("bcftools", "view", "-h", concatenated) + " > " + shlex.quote(str(header)),
        ],
        log=log,
    )
    lines = header.read_text(encoding="utf-8").splitlines()
    rebuilt = [
        lines[0],
        *header_lines,
        *(line for line in lines[1:] if not line.startswith(("##reference=", "##famed_"))),
    ]
    header.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")
    _run_shell(
        [
            _cmd("bcftools", "reheader", "-h", header, "-s", samples, "-o", output, concatenated),
        ],
        log=log,
    )


@dataclass(frozen=True)
class Concordance:
    shared_sites: int
    matching_sites: int
    shared_heterozygous: int
    matching_heterozygous: int

    @property
    def rate(self) -> float:
        return self.matching_sites / self.shared_sites if self.shared_sites else 0.0

    @property
    def heterozygous_rate(self) -> float:
        if not self.shared_heterozygous:
            return 0.0
        return self.matching_heterozygous / self.shared_heterozygous


def _unordered(allele1: str, allele2: str) -> str:
    return "".join(sorted((allele1, allele2)))


def concordance(
    imputed_rows: Iterable[dict[str, object]],
    comparison_rows: Iterable[dict[str, object]],
) -> Concordance:
    """Compare two normalized genotype row sets at shared, called rsIDs."""
    expected = {
        str(row["rsid"]): _unordered(str(row["allele1"]), str(row["allele2"]))
        for row in comparison_rows
        if str(row["allele1"]) not in {"-", "0", ""} and str(row["allele2"]) not in {"-", "0", ""}
    }
    shared = matching = shared_het = matching_het = 0
    for row in imputed_rows:
        rsid = str(row["rsid"])
        if rsid not in expected:
            continue
        call = _unordered(str(row["allele1"]), str(row["allele2"]))
        truth = expected[rsid]
        is_het = len(truth) == 2 and truth[0] != truth[1]
        shared += 1
        matching += call == truth
        shared_het += is_het
        matching_het += is_het and call == truth
    return Concordance(shared, matching, shared_het, matching_het)


def gate_failures(result: Concordance, *, min_overall: float, min_heterozygous: float) -> list[str]:
    """Reasons the imputed output fails the vendor-agreement gate (ADR-044)."""
    failures: list[str] = []
    if result.shared_sites == 0:
        failures.append("no shared called sites with the vendor file")
    if result.rate < min_overall:
        failures.append(f"overall concordance {result.rate:.4f} < {min_overall:.2f}")
    if result.heterozygous_rate < min_heterozygous:
        failures.append(
            f"heterozygous concordance {result.heterozygous_rate:.4f} < {min_heterozygous:.2f}"
        )
    return failures


def check_workdir_inputs(workdir: Path, fingerprint: str) -> None:
    """Refuse to reuse per-chromosome results produced from different inputs."""
    stamp = workdir / "inputs.fingerprint"
    if stamp.exists() and stamp.read_text(encoding="utf-8").strip() != fingerprint:
        raise LowpassImputationError(
            f"{workdir} holds results for different inputs; use a fresh workdir"
        )
    stamp.write_text(f"{fingerprint}\n", encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--person-id", required=True)
    parser.add_argument("--alignment", type=Path, required=True, help="CRAM or BAM (GRCh37)")
    parser.add_argument("--alignment-index", type=Path, help="defaults to <workdir>/alignment.crai")
    parser.add_argument("--reference-fasta", type=Path, required=True)
    parser.add_argument("--panel-dir", type=Path, required=True, help="chr<N>.vcf.gz files")
    parser.add_argument("--panel-label", default="1000 Genomes phase 3 (20130502)")
    parser.add_argument("--map-dir", type=Path, required=True, help="plink.chr<N>.GRCh37.map")
    parser.add_argument("--beagle-jar", type=Path, required=True, help="Beagle 4.1 jar")
    parser.add_argument("--java", type=Path, default=Path("java"))
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--reference-db", type=Path, default=DEFAULT_REFERENCE_DB)
    parser.add_argument(
        "--compare-with",
        type=Path,
        required=True,
        help="vendor raw DNA file: its rsIDs join the targets and it gates the result",
    )
    parser.add_argument("--min-concordance", type=float, default=0.95)
    parser.add_argument("--min-heterozygous-concordance", type=float, default=0.90)
    parser.add_argument("--chromosomes", default=",".join(DEFAULT_CHROMOSOMES))
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--output", type=Path, required=True, help="<name>.vcf.gz")
    args = parser.parse_args(argv)

    args.workdir.mkdir(parents=True, exist_ok=True)
    provider = detect_provider(args.compare_with)
    if provider is None:
        parser.error(f"{args.compare_with.name}: DNA format not recognised")
    comparison = parse_dna_variants(args.compare_with, provider, args.person_id, "comparison")
    targets = args.workdir / "targets.txt"
    alignment_sha256 = dna_file_checksum(args.alignment)
    check_workdir_inputs(
        args.workdir,
        f"{alignment_sha256} {dna_file_checksum(args.compare_with)} {args.panel_label}",
    )
    count = write_targets(
        targets,
        collect_target_rsids(args.reference_db, (str(row["rsid"]) for row in comparison)),
    )
    print(f"targets: {count:,} rsIDs")

    index = args.alignment_index or args.workdir / "alignment.crai"
    if not index.exists():
        _run_shell(
            [_cmd("samtools", "index", "-o", index, args.alignment)], log=args.workdir / "index.log"
        )

    inputs = ImputationInputs(
        alignment=args.alignment,
        alignment_index=index,
        reference_fasta=args.reference_fasta,
        panel_dir=args.panel_dir,
        map_dir=args.map_dir,
        beagle_jar=args.beagle_jar,
        java=args.java,
        workdir=args.workdir,
        targets=targets,
    )
    chromosomes = [c.strip() for c in args.chromosomes.split(",") if c.strip()]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        parts = list(pool.map(lambda c: impute_chromosome(inputs, c), chromosomes))

    merged = args.workdir / "merged.vcf.gz"
    merge_chromosomes(
        parts,
        merged,
        sample=args.person_id,
        header_lines=provenance_header_lines(
            alignment_name=args.alignment.name,
            alignment_sha256=alignment_sha256,
            panel_label=args.panel_label,
            imputed_on=datetime.now(UTC).date().isoformat(),
        ),
        log=args.workdir / "merge.log",
    )
    imputed_rows = parse_dna_variants(merged, "vcf", args.person_id, "imputed")
    print(f"imputed calls kept: {len(imputed_rows):,}")
    result = concordance(imputed_rows, comparison)
    print(
        f"concordance with {args.compare_with.name}: {result.rate:.4f} over "
        f"{result.shared_sites:,} shared sites; heterozygous "
        f"{result.heterozygous_rate:.4f} over {result.shared_heterozygous:,}"
    )
    failures = gate_failures(
        result,
        min_overall=args.min_concordance,
        min_heterozygous=args.min_heterozygous_concordance,
    )
    if failures:
        print("FAILED: " + "; ".join(failures) + "; output not written")
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(merged, args.output)
    print(f"wrote {args.output}")
    return 0
