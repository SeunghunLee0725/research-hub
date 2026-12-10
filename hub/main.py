from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from hub.api import agent_api, board_api
from hub.config import Settings
from hub.db.session import make_sessionmaker
from hub.web import actions, director, mobile, projects, routes, work, rnbd_products, rnbd_quotes
from hub.web.auth import LoginLimiter


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(title="research-hub", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.sessionmaker = make_sessionmaker(settings.database_url)
    app.state.login_limiter = LoginLimiter()
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret, session_cookie="hub_session",
                       max_age=settings.session_max_age_seconds, same_site="strict", https_only=False)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "web" / "static"), name="static")
    app.include_router(agent_api.router)
    app.include_router(board_api.router)
    app.include_router(routes.router)
    app.include_router(actions.router)
    app.include_router(projects.router)
    app.include_router(work.router)
    app.include_router(mobile.router)
    app.include_router(director.router)
    app.include_router(rnbd_quotes.router)
    app.include_router(rnbd_products.router)
    return app
