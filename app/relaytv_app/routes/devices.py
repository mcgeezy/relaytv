# SPDX-License-Identifier: GPL-3.0-only
from fastapi import APIRouter

from .. import devices


router = APIRouter()


@router.get("/devices")
def get_devices(refresh: bool = False):
    return devices.discover(force_refresh=bool(refresh))
