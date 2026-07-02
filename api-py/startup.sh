#!/bin/bash
# Azure App Service startup command for FastAPI (main.py exposes `app`).
# Uses gunicorn with uvicorn worker so async endpoints run correctly.
gunicorn --bind=0.0.0.0:8000 --timeout 600 --workers 2 -k uvicorn.workers.UvicornWorker main:app
