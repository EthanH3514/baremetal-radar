from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import re
import tomllib
from types import MappingProxyType
import unicodedata


CPU_TIERS = ("modern", "value", "legacy")
DEFAULT_CPU_THRESHOLDS = MappingProxyType({
    "modern": (3500, 26000),
    "value": (2500, 17000),
    "legacy": (2301, 10756),
})


@dataclass(frozen=True)
class CpuProfile:
    model: str
    single_core: int
    multi_core: int
    tier: str | None  # Tier used by older filter configurations.
    source: str


def classify_cpu(
    single_core: int,
    multi_core: int,
    thresholds: Mapping[str, tuple[int, int]] = DEFAULT_CPU_THRESHOLDS,
) -> str | None:
    """Return the highest tier for which both PassMark ratings meet the floors."""
    for tier in CPU_TIERS:
        min_single, min_multi = thresholds[tier]
        if single_core >= min_single and multi_core >= min_multi:
            return tier
    return None


_MARKS = re.compile(r"[®™]|\(\s*(?:r|tm)\s*\)", re.IGNORECASE)
_PUNCTUATION = str.maketrans({dash: "-" for dash in "‐‑‒–—―−_"})
_CPU_COUNT = r"(?:[0-9]+\s*[x×]\s*)?"
_PREFIX = re.compile(
    r"^(?:[0-9]+\s*[x×]\s*|(?:dual(?:[ -]+cpus?)?|\[dual[ -]+cpu\])[\s:-]+)?"
    r"(?:[0-9]{1,2}(?:st|nd|rd|th)[ -]+gen(?:eration)?[ -]+)?"
)
_INTEL_SUFFIX = r"([a-z][a-z0-9]*|[ -]+(?:kf|ks|k|f|t|hx|hk|h|u|p|s))?"
_AMD_SUFFIX = r"([ -]*x[ -]*3d|[a-z][a-z0-9]*|[ -]+(?:px|p|x|xt|g|ge|gt|f|u|hs|hx|h))?"
_EPYC_FAMILY = r"(?:genoa(?:-x)?|turin)"
# Provider labels often append core/thread counts and clock speeds to the model.
_DESCRIPTION = (
    r"(?:[\s,;:/()-]+(?:cpu|processor|with radeon graphics|"
    rf"{_CPU_COUNT}[0-9]+[ -]*(?:cores?|c)"
    rf"(?:[ /]*{_CPU_COUNT}[0-9]+[ -]*(?:threads?|t))?)"
    r"|(?:\s*@\s*|[\s,;:/()-]+(?:at\s+)?)[0-9]+(?:[.,][0-9]+)?\s*[gm]hz)*"
    r"[\s,.;:()]*"
)
_MODELS = tuple((re.compile(pattern + _DESCRIPTION), template) for pattern, template in (
    (r"(?:intel[ -]+)?(?:core[ -]+)?i[ -]*([3579])[ -]*([0-9]{4,5})" + _INTEL_SUFFIX,
     "i{}-{}{}"),
    (r"(?:intel[ -]+)?(?:core[ -]+)?ultra[ -]*([3579])[ -]+(?:processor[ -]+)?([0-9]{3})"
     + _INTEL_SUFFIX, "core ultra {} {}{}"),
    (r"(?:intel[ -]+)?(?:xeon[ -]+(?:cpu[ -]+)?)?(e[357]?|w[3579]?|d)[ -]*([0-9]{4})"
     r"([a-uw-z][a-z0-9]*|[ -]+[a-uw-z])?(?:[ -]*(v[ -]*[0-9]+))?", "xeon {}-{}{} {}"),
    (r"(?:intel[ -]+)?xeon[ -]+(?:cpu[ -]+)?(?:(bronze|silver|gold|platinum)[ -]+|6[ -]+)?"
     r"([0-9]{4})" + _INTEL_SUFFIX, "xeon {} {}{}"),
    (r"(?:amd[ -]+)?(?:ryzen[ -]+pro(?:[ -]+[3579])?|(?:ryzen[ -]*[3579]|r[3579])[ -]+pro)"
     r"[ -]+([0-9]{4})" + _AMD_SUFFIX, "ryzen pro {}{}"),
    (r"(?:amd[ -]+)?(?:ryzen[ -]*(?:[3579][ -]+)?|r[3579][ -]+)([0-9]{4})"
     + _AMD_SUFFIX, "ryzen {}{}"),
    (rf"(?:amd[ -]+)?epyc[ -]*(?:{_EPYC_FAMILY}[ -]+)?([0-9][a-z0-9]{{3}})"
     + _AMD_SUFFIX + rf"(?:[ -]+(?:{_EPYC_FAMILY}|\({_EPYC_FAMILY}\)))?", "epyc {}{}"),
))


def _normalize_processor(name: str) -> str:
    name = _PREFIX.sub("", name, count=1)
    for pattern, template in _MODELS:
        match = pattern.fullmatch(name)
        if match:
            parts = (re.sub(r"[ -]", "", part) for part in match.groups(default=""))
            return " ".join(template.format(*parts).split())
    return " ".join(re.findall(r"[a-z0-9]+", name))


def normalize_cpu(name: str) -> str:
    """Return a matching key for a processor name or a combined provider label."""
    text = unicodedata.normalize("NFKC", _MARKS.sub(" ", name)).casefold()
    text = _MARKS.sub(" ", text).translate(_PUNCTUATION)
    processors = (_normalize_processor(" ".join(part.split())) for part in text.split("+"))
    return " + ".join(dict.fromkeys(processors))


@cache
def _profiles() -> dict[str, CpuProfile]:
    path = Path(__file__).with_name("data") / "cpu_benchmarks.toml"
    with path.open("rb") as file:
        table = tomllib.load(file)
    benchmark = table["benchmark"]
    profiles = {}
    for group in (*CPU_TIERS, "additional"):
        for model, scores in table[group].items():
            single, multi = scores
            key = normalize_cpu(model)
            if key in profiles:
                raise ValueError(f"duplicate CPU benchmark model: {model}")
            source = benchmark["model_pages"].get(model, benchmark["name"])
            tier = classify_cpu(single, multi) if group == "additional" else group
            profiles[key] = CpuProfile(model, single, multi, tier, source)
    return profiles


def lookup_cpu(name: str) -> CpuProfile | None:
    """Look up offline per-CPU PassMark ratings for an identified processor model."""
    return _profiles().get(normalize_cpu(name))
