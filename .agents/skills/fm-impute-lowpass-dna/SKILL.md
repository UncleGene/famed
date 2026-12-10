---
name: fm-impute-lowpass-dna
description: Turn one person's low-pass whole-genome sequencing alignment (CRAM/BAM, GRCh37) into a compact imputed VCF the DNA importer accepts, gated on agreement with the vendor's raw DNA file, then discard the alignment.
metadata:
  reasoning_class: low
  business_logic: true
  minimum_capability: C0
  capability_reference: docs/references/model-capability-matrix.md
  related_requirements:
    - REQ-011
  related_decisions:
    - ADR-011
    - ADR-020
    - ADR-044
---

# When to use
- A person's inbox holds a `.cram` or `.bam` from low-pass sequencing; the inbox
  leaves it in place with a pointer to this skill.
- Do not use for chip exports or VCFs (use `fm-ingest-inbox`), for GRCh38
  alignments, or to upload sequencing data anywhere.

# Inputs
- `person_id`, the alignment, and the vendor's raw DNA file for the same
  sequencing run (required: it is the accuracy gate).
- Local tools: `samtools`, `bcftools`, `bgzip`, `tabix`, Java, and the Beagle 4.1
  jar.
- Public downloads in a scratch folder outside the repo: the GRCh37 reference
  FASTA matching the alignment's `@SQ` MD5s, 1000 Genomes phase 3 panel VCFs
  named `chr<N>.vcf.gz` with indexes, and PLINK GRCh37 genetic maps.

# Procedure
1. Read the alignment header: confirm GRCh37 contig names and lengths, and note
   depth from `samtools idxstats` (read count x read length / genome size).
2. Download the public inputs to the scratch folder. Ask before installing tools.
3. Run from the repo root (hours; per-chromosome results are reused on rerun):

   ```bash
   python scripts/impute_lowpass_cram.py --person-id <person_id> \
     --alignment <cram> --reference-fasta <fasta> --panel-dir <panel> \
     --map-dir <maps> --beagle-jar <beagle-4.1.jar> --java <java> \
     --workdir <scratch>/work --compare-with <vendor raw file> \
     --output data/inbox/<person_id>/<name>-imputed.vcf.gz
   ```

4. Read the concordance line. The helper writes the VCF only at or above
   `--min-concordance` (default 0.95) and `--min-heterozygous-concordance`
   (default 0.90). Use a fresh `--workdir` per alignment; the helper refuses a
   workdir holding results from other inputs.
5. Run `fm-ingest-inbox` to import the vendor raw file and the imputed VCF.
6. After the import is verified, delete the alignment and the scratch folder.
   Record what to re-download from the vendor, never the file itself.

# Skeptic pass
- Never import hard-call imputation of low-pass data; its probabilities are
  overconfident (ADR-044). The helper runs Beagle in likelihood mode only.
- A concordance below the gate is a stop, not a threshold to lower.
- Rare sites (panel MAF < 1%) are never kept: a confident reference call there
  comes from the population prior, not the reads.
- Vendor raw calls take precedence over imputed calls at shared sites
  (genotyped-over-imputed rule).
- Do not print rsIDs, genotypes, or paths in the summary.

# Output
```md
## Low-pass imputation
- Person:
- Depth (approx.):
- Imputed calls kept:
- Concordance with vendor file (overall / heterozygous):
- Output VCF:
- Alignment deleted: yes/no
```

# Hand-off
- Gate passed -> `fm-ingest-inbox`, then `fm-genetics` refreshes through the
  dependent-report cascade.
- Gate failed or no vendor file -> stop and report; offer importing the vendor
  raw file alone.
