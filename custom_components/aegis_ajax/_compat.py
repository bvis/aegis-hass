"""Names that depend on the Home Assistant version.

`vol` is the validation library, under the name the type checker needs.
Newer Home Assistant cores moved from voluptuous to probatio and alias the old
name when they start, so `import voluptuous` keeps working on every core we
support. A type checker doesn't see that alias: on the newer core it finds Home
Assistant's own signatures asking for probatio types. Those cores only run on
Python 3.14, and the one our Python 3.13 checks install predates the move, so
the check follows the Python version. At run time this module always imports
voluptuous.

`UpdateFailedUnreachable` exists from Home Assistant 2026.12, which logs it at
info level; older cores get a plain `UpdateFailed`.
"""

import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING and sys.version_info >= (3, 14):
    import probatio as vol
else:
    import voluptuous as vol

if TYPE_CHECKING:
    from homeassistant.helpers.update_coordinator import UpdateFailed as UpdateFailedUnreachable
else:
    try:
        from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
    except ImportError:
        from homeassistant.helpers.update_coordinator import (
            UpdateFailed as UpdateFailedUnreachable,
        )

__all__ = ["UpdateFailedUnreachable", "vol"]
