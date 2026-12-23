"""Re-export: this module lives in the service layer, so the CLI and the Web apply the same rules."""
from ..service import box_feasibility as _impl

globals().update({name: value for name, value in vars(_impl).items() if not name.startswith("__")})
__all__ = list(_impl.__all__)
