"""Fixed, simulated-only strategy identities and execution gates."""
from decimal import Decimal as D

PROFILES={
    "moderate":("v0.9-lab-momentum-015",D(".015")),
    "experimental":("v0.9-lab-momentum-005",D(".005")),
    "control":("v0.9-lab-no-edge-control",None),
}
FLOORS={strategy:floor for strategy,floor in PROFILES.values()}
