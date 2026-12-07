from __future__ import annotations
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.config import PROJECT_NAME
from app.routers import api
from app.seed import seed_if_empty
from app.services.orchestrate import reconcile_on_startup

seed_if_empty()
# 冷加载：上一进程在途的编排工人已死，残留 running 波账先收口，避免假在途。
reconcile_on_startup()

app = FastAPI(title=PROJECT_NAME)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
app.include_router(api.router, prefix="/api")


@app.get("/api/健康")
def health_check():
    return {"产品": PROJECT_NAME, "状态": "正常"}
