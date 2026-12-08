"""MongoDB access for the orders API.

BehaviorDiff gives each version its own mongod (a single-node replica set, so
transactions work) and passes its address in MONGODB_URI and the database name
in MONGODB_DB, so nothing here is shared between base and target.
"""

from __future__ import annotations

import os

from pymongo import MongoClient
from pymongo.database import Database

client: MongoClient = MongoClient(os.environ.get("MONGODB_URI", "mongodb://localhost:27017/?directConnection=true"))


def database() -> Database:
    return client[os.environ.get("MONGODB_DB", "orders")]
