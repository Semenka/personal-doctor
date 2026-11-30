"""Evidence ledger and bounded scenarios for 21st-century demography.

This is a context layer for the weekly Health OS brief, not a longevity
forecast and not a treatment recommender.  Early clinical signals stay out of
the demographic model unless a future maintainer adds explicit, population-
level mortality evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Tuple


@dataclass(frozen=True)
class EvidenceItem:
    """A source-backed claim with an explicit maturity and use boundary."""

    slug: str
    claim: str
    status: str
    evidence_class: str  # observed | plausible | speculative
    population_or_endpoint: str
    source_url: str
    verified_on: str = "2026-10-31"
    demography_use: str = "context_only"
    note: str = ""


# The ledger deliberately records both promising signals and the limits of the
# supplied claims.  URLs point to primary registries/publications, not blogs.
EVIDENCE: Tuple[EvidenceItem, ...] = (
    EvidenceItem(
        "population-baseline",
        "UN population projections model falling fertility together with rising survival and ageing.",
        "observed",
        "observed",
        "World Population Prospects 2024; population, births, deaths and age structure",
        "https://population.un.org/wpp/",
        note="Low fertility does not by itself determine future population: survival, age structure and migration also matter.",
    ),
    EvidenceItem(
        "melanoma-mrna-vaccine",
        "Personalised V940 plus pembrolizumab has a phase-2b melanoma signal; phase 3 is a separate ongoing study.",
        "phase_2b_and_phase_3",
        "observed",
        "KEYNOTE-942 phase 2b; V940-001 phase 3 registry; recurrence-free survival",
        "https://pubmed.ncbi.nlm.nih.gov/38246194/",
        note="The registry does not support calling this an FDA-approved phase-3 vaccine or a population mortality intervention.",
    ),
    EvidenceItem(
        "rectal-immunotherapy",
        "Dostarlimab can produce deep responses in selected dMMR/MSI-H rectal cancer; the effect is biomarker- and trial-specific.",
        "clinical_trial",
        "observed",
        "Locally advanced dMMR/MSI-H rectal cancer; complete clinical response endpoint",
        "https://pubmed.ncbi.nlm.nih.gov/42927858/",
        note="This is not evidence that all rectal-cancer patients avoid surgery, chemotherapy and radiotherapy.",
    ),
    EvidenceItem(
        "protac-milestone",
        "Vepdegestrant is reported as the first FDA-approved oral PROTAC, a targeted-degradation milestone.",
        "approved",
        "observed",
        "ER-positive/ESR1-mutated breast cancer; drug-class approval milestone",
        "https://pubmed.ncbi.nlm.nih.gov/42820956/",
        note="A new drug modality is not evidence of longer human lifespan.",
    ),
    EvidenceItem(
        "hae-gene-editing",
        "NTLA-2002 is an in-vivo CRISPR treatment being studied for hereditary angioedema.",
        "phase_1_2",
        "observed",
        "Adults with hereditary angioedema; attack-rate and safety endpoints",
        "https://clinicaltrials.gov/study/NCT05120830",
        note="Promising attack reductions remain early clinical evidence, not an approved general therapy.",
    ),
    EvidenceItem(
        "ldl-gene-editing",
        "VERVE-102 is an early clinical gene-editing programme for severe cardiovascular risk.",
        "phase_1",
        "observed",
        "Familial hypercholesterolaemia/premature coronary disease; safety and LDL endpoints",
        "https://clinicaltrials.gov/study/NCT06164730",
        note="A small early study cannot justify assuming a one-time lifelong LDL cure.",
    ),
    EvidenceItem(
        "lenacapavir-prep",
        "Long-acting lenacapavir is a major HIV-prevention advance with implementation studies underway.",
        "approved_and_implementation",
        "observed",
        "HIV pre-exposure prophylaxis; infection incidence and delivery endpoints",
        "https://clinicaltrials.gov/study/NCT07047716",
        note="Clinical efficacy and the scale of rollout are separate questions.",
    ),
    EvidenceItem(
        "partial-reprogramming",
        "ER-100 has entered a first-in-human phase-1 safety study for optic-nerve conditions.",
        "phase_1",
        "observed",
        "Glaucoma or NAION; safety/tolerability endpoint",
        "https://clinicaltrials.gov/study/NCT07290244",
        note="A safety study is not proof of systemic rejuvenation or extended lifespan.",
    ),
    EvidenceItem(
        "alzheimers-blood-test",
        "Blood biomarkers can improve evaluation of cognitive impairment, but are not a ten-year personal lifespan forecast.",
        "diagnostic_research",
        "observed",
        "Brain-amyloid biomarker test; clinical evaluation of cognitive impairment",
        "https://pubmed.ncbi.nlm.nih.gov/37550958/",
        note="Diagnostic performance, screening policy and disease-modifying treatment are different claims.",
    ),
    EvidenceItem(
        "oral-glp1",
        "Oral incretin therapies are advancing, but 'weight and related disease are solved' is not supported.",
        "mixed_approved_and_phase_3",
        "observed",
        "Oral semaglutide/orforglipron studies; weight and safety endpoints",
        "https://pubmed.ncbi.nlm.nih.gov/42962687/",
        note="Access, adherence, contraindications, durability and cardiovascular outcomes still matter.",
    ),
    EvidenceItem(
        "hearing-gene-therapy",
        "The supplied claim of a freely distributed first approved hereditary-deafness gene therapy was not verified here.",
        "unverified",
        "observed",
        "Requires a regulator decision and product/label source before inclusion as an approval",
        "https://www.fda.gov/vaccines-blood-biologics/cellular-gene-therapy-products",
        note="Unverified is not the same as disproved; do not use it in a demographic scenario.",
    ),
)


@dataclass(frozen=True)
class Scenario:
    """Illustrative sensitivity ranges, not empirical forecasts."""

    slug: str
    label: str
    mortality_factor: Tuple[float, float]
    fertility_factor: Tuple[float, float]


SCENARIOS: Tuple[Scenario, ...] = (
    Scenario("baseline", "Baseline: no change in mortality or fertility", (1.00, 1.00), (1.00, 1.00)),
    Scenario("healthspan", "Healthspan improvement: modest mortality benefit", (0.96, 1.00), (0.98, 1.02)),
    Scenario("breakthrough", "Breakthrough longevity: large but uncertain mortality benefit", (0.70, 0.95), (0.90, 1.05)),
)


def model_eligible(item: EvidenceItem) -> bool:
    """Only explicit population-level mortality evidence may enter a forecast.

    No current ledger item qualifies.  In particular, phase 1/2 results,
    approved cancer drugs, diagnostics and prevention programmes remain
    context until someone supplies direct demographic evidence.
    """

    return item.status == "approved" and item.demography_use == "population_mortality"


def _project_range(
    initial_population: float,
    years: int,
    annual_births: float,
    annual_deaths: float,
    net_migration: float,
    scenario: Scenario,
) -> Tuple[float, float]:
    """Project a low/high range with fixed annual flows for sensitivity tests."""

    low = high = float(initial_population)
    for _ in range(years):
        low += annual_births * scenario.fertility_factor[0] - annual_deaths * scenario.mortality_factor[1] + net_migration
        high += annual_births * scenario.fertility_factor[1] - annual_deaths * scenario.mortality_factor[0] + net_migration
        low = max(0.0, low)
        high = max(low, high)
    return low, high


def project_scenarios(
    initial_population: float,
    years: int,
    annual_births: float,
    annual_deaths: float,
    net_migration: float = 0.0,
) -> Dict[str, Dict[str, float]]:
    """Return bounded low/high scenario outputs without asserting a forecast."""

    if initial_population < 0 or years < 0 or annual_births < 0 or annual_deaths < 0:
        raise ValueError("population, years, births and deaths must be non-negative")
    return {
        s.slug: dict(zip(("low", "high"), _project_range(
            initial_population, years, annual_births, annual_deaths, net_migration, s
        )))
        for s in SCENARIOS
    }


def _items_for(classes: Iterable[str]) -> List[EvidenceItem]:
    wanted = set(classes)
    return [item for item in EVIDENCE if item.evidence_class in wanted]


def render_demography_21c() -> str:
    """Render a concise, source-linked section for the weekly brief."""

    lines = [
        "## 🌍 21st-century demography",
        "This is a research context layer: falling fertility must be analysed together with survival, ageing, migration and age structure.",
        "Clinical advances below are not converted into personal life-expectancy or treatment assumptions.",
        "",
        "**Observed evidence**",
    ]
    for item in _items_for(("observed",)):
        lines.append(f"- {item.claim} [{item.status}]({item.source_url})")
    lines.extend([
        "",
        "**Model guardrails**",
        "- Early trials, diagnostics and single-patient milestones are context only; none currently qualifies as population-level mortality evidence.",
        "- Use baseline / healthspan / breakthrough as sensitivity bands, not as a single forecast.",
        "- Illustrative scenario ranges are analyst inputs and must be replaced by country-specific births, deaths, migration and age-structured data before use.",
        "",
        "**Uncertainty**",
        "- The ledger contains approved, trial-stage and unverified claims; approval does not imply a demographic effect.",
    ])
    return "\n".join(lines)

