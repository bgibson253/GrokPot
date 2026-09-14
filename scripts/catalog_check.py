"""Read-only validation of a supplied catalog snapshot; never discovers providers."""
import math
import re

def inspect_catalog(config, catalog):
    if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
        raise ValueError("catalog requires a models array")
    index = {}
    for row in catalog["models"]:
        if not isinstance(row, dict) or not isinstance(row.get("provider"), str) or not isinstance(row.get("model"), str) or not isinstance(row.get("account", "default"), str):
            raise ValueError("catalog rows require provider and model identifiers")
        key = (row["provider"], row.get("account", "default"), row["model"])
        if key in index:
            raise ValueError("catalog contains duplicate model/account rows")
        index[key] = row
    findings = []
    for tier, spec in [("default", config.get("default_model"))] + sorted(config.get("tier_models", {}).items()):
        if spec == "default":
            spec = config.get("default_model")
        match = re.fullmatch(r"([a-z0-9_-]+)(?:@([a-z0-9-]+))?:([^\s]+)", spec) if isinstance(spec, str) else None
        if not match:
            findings.append((3,tier,"Auto/unresolved model: use Backend preflight for the resolved selection"));continue
        provider, account, model = match.groups()
        account = account or "default"
        row = index.get((provider,account,model))
        subject = f"{tier} / {provider}@{account} / {model}"
        if row is None:
            findings.append((2,subject,"Model is absent from the supplied catalog; choose an available model in Settings > Models"));continue
        price = row.get("price", {})
        valid_price = isinstance(price, dict) and all(type(price.get(k)) in (int,float) and math.isfinite(price[k]) and price[k] >= 0 for k in ("input","output"))
        context = row.get("context_length")
        valid_context = type(context) is int and context > 0
        if not valid_price:
            findings.append((3,subject,"Unknown price; update catalog/provider pricing in Settings > Models"))
        if not valid_context:
            findings.append((3,subject,"Unknown context length; update the catalog in Settings > Models"))
        if valid_price and valid_context:
            findings.append((0,subject,f"${price['input']:.2f}/${price['output']:.2f} per million tokens; context {context:,}"))
    return findings
