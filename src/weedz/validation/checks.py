"""Import each dataset's checks so they register. Add one line per new check module."""

import weedz.validation.cocostuff  # noqa: F401
import weedz.validation.cwfid  # noqa: F401
import weedz.validation.imageweeds  # noqa: F401
import weedz.validation.imageweeds_v6  # noqa: F401
import weedz.validation.inat2021  # noqa: F401
import weedz.validation.openimages  # noqa: F401
import weedz.validation.phenobench  # noqa: F401
import weedz.validation.plantclef2024  # noqa: F401
import weedz.validation.plantclef2024_v6  # noqa: F401
import weedz.validation.roadside  # noqa: F401
import weedz.validation.roadside_v6  # noqa: F401
