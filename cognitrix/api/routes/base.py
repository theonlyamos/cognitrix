from fastapi import APIRouter

from ...config import API_VERSION

# Where every API route lives. The app adds this when it includes the router
# (api/main.py), not here: FastAPI works out each route of a router that is
# included with a prefix when it is first needed, instead of all of them while
# the app is still starting.
API_PREFIX = f"/api/{API_VERSION}"

api_router = APIRouter()
