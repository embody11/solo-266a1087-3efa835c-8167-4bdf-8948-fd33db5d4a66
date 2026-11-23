"""本地开发入口：python run.py"""
from app import create_app
from app.db import init_db
import os

if __name__ == "__main__":
    if not os.path.exists(os.environ.get("MARKET_DB", "market.db")):
        init_db(seed=True)
    app = create_app()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
