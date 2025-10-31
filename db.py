# db.py - Enhanced Database Layer for VyaapaarAI v2.0
"""
MongoDB database layer with async Motor.
Handles conversations, carts, orders, inventory, merchants, and knowledge base.
UPDATED: Fixed datetime deprecation, TTL indexes, to_list() calls, error handling, async safety
VERSION: 2.0.1 (Fixed get_product logic)
"""

import asyncio
import logging
import re # Added missing import
from typing import Dict, List, Optional, AsyncGenerator
from datetime import datetime, timezone, timedelta
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from bson import ObjectId
from bson.errors import InvalidId
from pymongo.errors import DuplicateKeyError, ServerSelectionTimeoutError # Added ServerSelectionTimeoutError
# Removed unused MongoClient, Collection, Database imports
from dotenv import load_dotenv
import os # Added missing import for os

load_dotenv()

logger = logging.getLogger(__name__)


class Database:
    """
    MongoDB database interface for VyaapaarAI.
    Handles conversations, carts, orders, inventory, merchants, and knowledge base.
    Thread-safe and async-first design.
    """

    def __init__(self, mongo_uri: Optional[str] = None, db_name: Optional[str] = None):
        """
        Initialize MongoDB connection.

        Args:
            mongo_uri: MongoDB connection URI (defaults to env var or localhost)
            db_name: Database name (defaults to env var or vyaapaar_ai)
        """
        # FIX: Changed os.getenv to look for MONGO_URI instead of MONGODB_URI
        self.mongo_uri = mongo_uri or os.getenv("MONGO_URI", "mongodb://localhost:27017")
        self.db_name = db_name or os.getenv("DB_NAME", "vyaapaar_ai")

        self.client: Optional[AsyncIOMotorClient] = None
        self.db: Optional[AsyncIOMotorDatabase] = None
        self._initialized = False

        logger.info(f"Database configured: uri={self.mongo_uri}, db={self.db_name}")

    async def initialize(self):
        """
        Initialize database connection and create indexes.
        Must be called during app startup.
        """
        if self._initialized:
            logger.warning("Database already initialized")
            return

        try:
            # Create async motor client
            # Added serverSelectionTimeoutMS for faster failure on connection issues
            self.client = AsyncIOMotorClient(self.mongo_uri, serverSelectionTimeoutMS=5000)

            # --- Test Connection BEFORE assigning self.db ---
            # The ismaster command is cheap and does not require auth.
            await self.client.admin.command('ismaster')
            logger.info("MongoDB connection successful (pre-auth check).")
            # --- End Connection Test ---

            self.db = self.client[self.db_name]

            # Verify connection with an authenticated command (like ping)
            await self.db.command("ping")
            logger.info("MongoDB connection verified (authenticated ping successful)")

            # Create indexes
            await self._create_indexes()

            self._initialized = True
            logger.info(f"Database initialized: {self.db_name}")

        # Catch specific connection errors
        except ServerSelectionTimeoutError as sste:
             logger.critical(f"MongoDB connection failed: Timeout selecting server. URI: {self.mongo_uri}. Error: {sste}", exc_info=True)
             logger.critical("Check: Is MongoDB running? Is the URI correct? Is the IP whitelisted (if using Atlas)?")
             raise  # Re-raise to stop app startup
        except Exception as e:
            logger.error(f"Failed to initialize database: {e}", exc_info=True)
            # Re-raise the exception to prevent the app from starting in a bad state
            raise

    async def _create_indexes(self):
        """
        Create all indexes for performance optimization.
        Uses asyncio.gather for parallel creation.
        """
        # FIX: Changed check from 'if not self.db:' to 'if self.db is None:'
        if self.db is None:
            logger.error("Database not initialized, cannot create indexes")
            raise RuntimeError("Database not initialized before creating indexes")

        index_tasks = []

        try:
            # Conversations collection
            conversations = self.db["conversations"]
            index_tasks.extend([
                conversations.create_index("conversation_id", unique=True),
                conversations.create_index("customer_phone"),
                conversations.create_index("merchant_id"),
                conversations.create_index("created_at")
            ])

            # Carts collection with TTL
            carts = self.db["carts"]
            index_tasks.extend([
                carts.create_index("conversation_id", unique=True),
                # TTL index on created_at for 24 hours
                carts.create_index("created_at", expireAfterSeconds=86400),
                carts.create_index("merchant_id")
            ])

            # Orders collection
            orders = self.db["orders"]
            index_tasks.extend([
                orders.create_index("order_id", unique=True),
                orders.create_index("customer_phone"),
                orders.create_index("merchant_id"),
                orders.create_index("status"),
                orders.create_index("created_at"),
                orders.create_index([("merchant_id", 1), ("status", 1)]),
                orders.create_index("expiry_time") # Consider TTL if applicable
            ])

            # Inventory collection (LEGACY - NOW USING 'products')
            inventory = self.db["inventory"]
            index_tasks.extend([
                # Unique on merchant + product_id (canonical id)
                inventory.create_index([("merchant_id", 1), ("product_id", 1)], unique=True, name="unique_merchant_product_id"),
                # Unique on merchant + product_name to prevent duplicates by name
                inventory.create_index([("merchant_id", 1), ("product_name", 1)], unique=True, name="unique_merchant_product"),
                inventory.create_index("merchant_id"),
                inventory.create_index("product_name") # Consider text index if searching name often
            ])
            
            # Products collection (NEW - This is the correct one)
            products = self.db["products"]
            index_tasks.extend([
                products.create_index([("merchant_id", 1), ("sku", 1)], unique=True, sparse=True), # SKU should be unique per merchant
                products.create_index([("merchant_id", 1), ("product_name", 1)]),
                products.create_index("merchant_id"),
                products.create_index("category"),
                products.create_index("product_id") # <-- Add index for product_id field
            ])


            # Merchants collection
            merchants = self.db["merchants"]
            index_tasks.extend([
                merchants.create_index("merchant_id", unique=True),
                merchants.create_index("phone")
            ])

            # Execute all index creations in parallel
            await asyncio.gather(*index_tasks)
            logger.info("All database indexes ensured successfully")

        except Exception as e:
            # Log specific index errors if possible, but don't prevent startup
            logger.error(f"Error ensuring indexes: {e}", exc_info=True)
            # Raise here if index creation is critical for startup
            # raise

    async def initialize_indexes(self):
        """Create additional indexes (e.g., knowledge_base text indexes)."""
        if self.db is None:
            raise RuntimeError("Database not initialized")
        try:
            kb = self.db["knowledge_base"]
            await kb.create_index("merchant_id")
            await kb.create_index("category")
            # Text index on content/title for search
            try:
                await kb.create_index([
                    ("content", "text"),
                    ("title", "text")
                ])
            except Exception as text_idx_err:
                logger.warning(f"Could not create text index on knowledge_base: {text_idx_err}")
            logger.info("Knowledge base indexes ensured successfully")

            # Products indexes
            products = self.db["products"]
            await products.create_index("merchant_id")
            await products.create_index("category")
            try:
                await products.create_index([("product_name", "text")])
            except Exception as prod_text_idx_err:
                logger.warning(f"Could not create text index on products: {prod_text_idx_err}")

            # Inventory alerts indexes
            alerts = self.db["inventory_alerts"]
            await alerts.create_index("merchant_id")
            await alerts.create_index("product_id")

            # Stock transactions indexes
            tx = self.db["stock_transactions"]
            await tx.create_index("merchant_id")
            await tx.create_index("product_id")

            # Alerts collection indexes (general alerts)
            try:
                logger.info("Creating indexes for alerts collection...")
                alerts_general = self.db["alerts"]
                await alerts_general.create_index("merchant_id")
                await alerts_general.create_index("severity")
                await alerts_general.create_index([("created_at", -1)])
                await alerts_general.create_index("product_id")
                await alerts_general.create_index("status")
                await alerts_general.create_index([
                    ("merchant_id", 1),
                    ("severity", -1),
                    ("created_at", -1),
                ])
                logger.info("Alert indexes created")
            except Exception as alerts_idx_err:
                logger.warning(f"Could not create indexes on alerts: {alerts_idx_err}")

            # ✨ NEW: ORDER INDEXES
            try:
                logger.info("Creating order indexes...")
                orders = self.db["orders"]
                await orders.create_index("merchant_id")
                await orders.create_index("status")
                await orders.create_index([
                    ("merchant_id", 1),
                    ("status", 1)
                ])
                await orders.create_index("customer_phone")
                await orders.create_index([("created_at", -1)])

                # Stock transactions
                await tx.create_index("order_id")
                await tx.create_index("merchant_id")

                logger.info("✅ Order indexes created")
            except Exception as e:
                logger.error(f"Index creation error: {e}")
                raise

        except Exception as e:
            logger.error(f"Error creating knowledge_base indexes: {e}")

    async def get_collection(self, name: str):
        """
        Return a Motor collection handle. Helper used by other modules.
        """
        if self.db is None:
            raise RuntimeError("Database not initialized")
        return self.db[name]

    async def health_check(self) -> bool:
        """
        Check if database connection is healthy.

        Returns:
            True if connection healthy, False otherwise
        """
        if self.db is None:
            logger.warning("Database not initialized for health check")
            return False

        try:
            # Use a timeout shorter than the server selection timeout
            await asyncio.wait_for(self.db.command("ping"), timeout=2.0)
            return True
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False

    # ========== CONVERSATION METHODS (v1.0 - preserved) ==========

    async def save_conversation_message(
        self,
        conversation_id: str,
        message: Dict
    ):
        """
        Save message to conversation history.

        Args:
            conversation_id: Unique conversation identifier
            message: Message dictionary to save
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        conversations = self.db["conversations"]

        try:
            await conversations.update_one(
                {"conversation_id": conversation_id},
                {
                    "$push": {"messages": message},
                    "$set": {"updated_at": datetime.now(timezone.utc)}
                },
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error saving conversation message: {e}", exc_info=True)
            raise

    async def get_conversation_history(
        self,
        conversation_id: str,
        limit: int = 10
    ) -> List[Dict]:
        """
        Retrieve recent conversation messages.

        Args:
            conversation_id: Conversation identifier
            limit: Maximum messages to retrieve

        Returns:
            List of message dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        conversations = self.db["conversations"]

        try:
            doc = await conversations.find_one(
                {"conversation_id": conversation_id},
                # Project only the messages field, slicing it
                {"_id": 0, "messages": {"$slice": -limit}}
            )

            if not doc:
                return []

            return doc.get("messages", [])

        except Exception as e:
            logger.error(f"Error retrieving conversation history: {e}")
            return []

    async def get_conversation_context(
        self,
        conversation_id: str
    ) -> Optional[Dict]:
        """
        Get full conversation context.

        Args:
            conversation_id: Conversation identifier

        Returns:
            Full conversation document or None
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        conversations = self.db["conversations"]

        try:
            return await conversations.find_one({"conversation_id": conversation_id})
        except Exception as e:
            logger.error(f"Error getting conversation context: {e}")
            return None

    # ========== CART METHODS (v2.0 - new) ==========

    async def get_cart(self, conversation_id: str) -> Optional[Dict]:
        """
        Retrieve cart for conversation.

        Args:
            conversation_id: Conversation identifier

        Returns:
            Cart dictionary or None if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        carts = self.db["carts"]

        try:
            return await carts.find_one({"conversation_id": conversation_id})
        except Exception as e:
            logger.error(f"Error retrieving cart: {e}")
            return None

    async def upsert_cart(self, cart_data: Dict):
        """
        Create or update cart.

        Args:
            cart_data: Cart dictionary to upsert
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        carts = self.db["carts"]
        conversation_id = cart_data.get("conversation_id")
        if not conversation_id:
             raise ValueError("conversation_id is required in cart_data")

        try:
            # Ensure created_at only on insert and avoid conflicts if provided in cart_data
            now = datetime.now(timezone.utc)
            # Force updated_at to a datetime value
            cart_data["updated_at"] = now
            # Prevent conflict between $set and $setOnInsert on created_at
            if "created_at" in cart_data:
                del cart_data["created_at"]
            await carts.update_one(
                {"conversation_id": conversation_id},
                {
                    "$set": cart_data,
                    "$setOnInsert": {"created_at": now}
                },
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error upserting cart: {e}", exc_info=True)
            raise

    async def delete_cart(self, conversation_id: str) -> bool:
        """
        Delete cart (after order creation or expiry).

        Args:
            conversation_id: Conversation identifier

        Returns:
            True if cart was deleted, False if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        carts = self.db["carts"]

        try:
            result = await carts.delete_one({"conversation_id": conversation_id})
            return result.deleted_count > 0
        except Exception as e:
            logger.error(f"Error deleting cart: {e}")
            return False

    # ========== ORDER METHODS (v2.0 - new) ==========

    async def create_order(self, order_data: Dict) -> str:
        """
        Create new order with duplicate key handling.

        Args:
            order_data: Order dictionary to create

        Returns:
            Inserted order ID (as string BSON ObjectId)

        Raises:
            ValueError: If order ID already exists
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            # Ensure created_at and updated_at are set
            now = datetime.now(timezone.utc)
            order_data["created_at"] = now
            order_data["updated_at"] = now
            result = await orders.insert_one(order_data)
            logger.info(f"Order {order_data.get('order_id')} created in database")
            return str(result.inserted_id)

        except DuplicateKeyError:
            order_id = order_data.get("order_id")
            logger.error(f"Duplicate order ID: {order_id}")
            raise ValueError(f"Order {order_id} already exists")

        except Exception as e:
            logger.error(f"Error creating order: {e}", exc_info=True)
            raise

    async def get_order(self, order_id: str) -> Optional[Dict]:
        """
        Retrieve order by ID.

        Args:
            order_id: Order identifier

        Returns:
            Order dictionary or None if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            return await orders.find_one({"order_id": order_id})
        except Exception as e:
            logger.error(f"Error retrieving order {order_id}: {e}")
            return None

    async def update_order(self, order_id: str, order_data: Dict):
        """
        Update existing order. Sets updated_at timestamp.

        Args:
            order_id: Order identifier
            order_data: Updated order data (fields to $set)
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            # Build update spec supporting operator-style payloads
            now = datetime.now(timezone.utc)
            # If any top-level key is a Mongo operator, treat as operator update
            has_operator = any(isinstance(k, str) and k.startswith("$") for k in order_data.keys())

            if has_operator:
                update_spec = dict(order_data)  # shallow copy
                # Ensure updated_at is placed under $set
                if "$set" not in update_spec or not isinstance(update_spec.get("$set"), dict):
                    update_spec["$set"] = {}
                update_spec["$set"]["updated_at"] = now
            else:
                # Plain field updates -> wrap in $set and add updated_at
                fields = dict(order_data)
                fields["updated_at"] = now
                update_spec = {"$set": fields}

            result = await orders.update_one(
                {"order_id": order_id},
                update_spec
            )

            if result.matched_count == 0:
                logger.warning(f"Order {order_id} not found for update")
            else:
                logger.debug(f"Order {order_id} updated (Modified: {result.modified_count})")

        except Exception as e:
            logger.error(f"Error updating order {order_id}: {e}", exc_info=True)
            raise

    async def get_orders_by_customer(
        self,
        customer_phone: str,
        limit: int = 10,
        status_filter: Optional[str] = None
    ) -> List[Dict]:
        """
        Get orders for a customer.

        Args:
            customer_phone: Customer phone number
            limit: Maximum orders to retrieve
            status_filter: Optional status filter (string or enum)

        Returns:
            List of order dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            query = {"customer_phone": customer_phone}

            if status_filter:
                # Handle both enum and string status
                status_value = status_filter
                if hasattr(status_filter, 'value'):
                    status_value = status_filter.value
                query["status"] = str(status_value).lower()

            cursor = orders.find(query).sort("created_at", -1).limit(limit)
            # Ensure length matches limit for safety
            return await cursor.to_list(length=limit)

        except Exception as e:
            logger.error(f"Error retrieving customer orders: {e}")
            return []

    async def get_orders_by_merchant(
        self,
        merchant_id: str,
        status_filter: Optional[str] = None,
        limit: int = 50
    ) -> List[Dict]:
        """
        Get orders for merchant dashboard.

        Args:
            merchant_id: Merchant identifier
            status_filter: Optional status filter
            limit: Maximum orders to retrieve

        Returns:
            List of order dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            query = {"merchant_id": merchant_id}

            if status_filter:
                status_value = status_filter
                if hasattr(status_filter, 'value'):
                    status_value = status_filter.value
                query["status"] = str(status_value).lower()

            cursor = orders.find(query).sort("created_at", -1).limit(limit)
            return await cursor.to_list(length=limit)

        except Exception as e:
            logger.error(f"Error retrieving merchant orders: {e}")
            return []

    async def get_orders_by_status(
        self,
        status: str,
        limit: int = 1000
    ) -> List[Dict]:
        """
        Get orders with specific status (for background jobs).

        Args:
            status: Order status to filter
            limit: Maximum orders to retrieve

        Returns:
            List of order dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            cursor = orders.find({"status": str(status).lower()}).limit(limit)
            return await cursor.to_list(length=limit)

        except Exception as e:
            logger.error(f"Error retrieving orders by status: {e}")
            return []

    async def stream_orders_by_status(
        self,
        status: str,
        batch_size: int = 100
    ) -> AsyncGenerator[List[Dict], None]:
        """
        Stream orders by status in batches to avoid memory overload.

        Args:
            status: Order status to filter
            batch_size: Number of orders per batch

        Yields:
            Batches of order dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        orders = self.db["orders"]

        try:
            cursor = orders.find({"status": str(status).lower()})
            batch = []

            async for doc in cursor:
                batch.append(doc)
                if len(batch) >= batch_size:
                    yield batch
                    batch = []

            if batch: # Yield any remaining documents
                yield batch

        except Exception as e:
            logger.error(f"Error streaming orders: {e}", exc_info=True)
            # Stop the generator on error
            return

    # ========== MERCHANT METHODS ==========

    async def get_merchant(self, merchant_id: str) -> Optional[Dict]:
        """
        Retrieve merchant data.

        Args:
            merchant_id: Merchant identifier

        Returns:
            Merchant dictionary or None if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        merchants = self.db["merchants"]

        try:
            return await merchants.find_one({"merchant_id": merchant_id})
        except Exception as e:
            logger.error(f"Error retrieving merchant {merchant_id}: {e}")
            return None

    async def update_merchant(self, merchant_id: str, merchant_data: Dict):
        """
        Update merchant information.

        Args:
            merchant_id: Merchant identifier
            merchant_data: Updated merchant data
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        merchants = self.db["merchants"]

        try:
            # Ensure updated_at is set
            merchant_data["updated_at"] = datetime.now(timezone.utc)
            await merchants.update_one(
                {"merchant_id": merchant_id},
                {
                    "$set": merchant_data,
                    "$setOnInsert": {"created_at": datetime.now(timezone.utc)}
                },
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error updating merchant: {e}", exc_info=True)
            raise

    # ========== INVENTORY METHODS (v1.0 - preserved with extensions) ==========

    async def get_product(self, merchant_id: str, product_id: str) -> Optional[Dict]:
        """
        Get product details.
        
        --- LOGIC FIX v2.0.1 ---
        We must query for 'product_id' FIELD first, as this is what the AI pipeline
        prioritizes. If that fails, THEN we attempt to query by '_id' (BSON ID).
        This reverse the previous (buggy) logic.

        Args:
            merchant_id: Merchant identifier
            product_id: Product identifier (can be 'product_id' string or '_id' string)

        Returns:
            Product dictionary or None if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"] # Always query 'products' collection

        try:
            product = None
            
            # 1. --- NEW FIRST STEP ---
            # Try to find by the 'product_id' FIELD first.
            # This is what the AI pipeline saves in the cart.
            if product_id and not isinstance(product_id, ObjectId):
                product = await inventory.find_one({
                    "merchant_id": merchant_id,
                    "product_id": product_id
                })
            
            # 2. --- FALLBACK STEP ---
            # If not found (or if it was an ObjectId), try converting to ObjectId and checking _id.
            if product is None:
                try:
                    oid = ObjectId(product_id)
                    product = await inventory.find_one({
                        "merchant_id": merchant_id,
                        "_id": oid
                    })
                except (InvalidId, TypeError):
                     # This is fine, it just means product_id was not an ObjectId string
                     logger.debug(f"ID {product_id} is not a valid ObjectId, continuing.")
                     pass # product remains None

            if product and product.get("_id"):
                product["_id"] = str(product["_id"]) # Standardize _id to string
            
            return product
            
        except Exception as e:
            logger.error(f"Error retrieving product: {e}")
            return None

    async def get_product_by_bson_id(
        self,
        merchant_id: str,
        bson_id_str: str
    ) -> Optional[Dict]:
        """
        Get product by MongoDB _id (string form). Returns None on invalid id or not found.
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]
        try:
            oid = ObjectId(bson_id_str)
        except (InvalidId, TypeError):
            return None
        try:
            product = await inventory.find_one({
                "merchant_id": merchant_id,
                "_id": oid
            })
            if product and product.get("_id"):
                product["_id"] = str(product["_id"])
            return product
        except Exception as e:
            logger.error(f"Error retrieving product by _id: {e}")
            return None

    async def get_product_by_name(
        self,
        merchant_id: str,
        product_name: str
    ) -> Optional[Dict]:
        """
        Find product by name (case-insensitive).

        Args:
            merchant_id: Merchant identifier
            product_name: Product name to search

        Returns:
            Product dictionary or None if not found
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]

        try:
            # Normalize input (strip) and match case-insensitively
            normalized_name = (product_name or "").strip()
            product = await inventory.find_one({
                "merchant_id": merchant_id,
                "product_name": {"$regex": f"^{re.escape(normalized_name)}$", "$options": "i"}
            })
            
            if product and product.get("_id"):
                product["_id"] = str(product["_id"])
            
            return product

        except Exception as e:
            logger.error(f"Error finding product by name: {e}")
            return None

    async def get_product_by_sku(
        self,
        merchant_id: str,
        sku: str
    ) -> Optional[Dict]:
        """
        Find product by SKU.
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]
        try:
            product = await inventory.find_one({
                "merchant_id": merchant_id,
                "sku": sku
            })
            if product and product.get("_id"):
                product["_id"] = str(product["_id"])
            return product
        except Exception as e:
            logger.error(f"Error finding product by sku: {e}")
            return None

    async def update_product_stock(
        self,
        merchant_id: str,
        product_id: str, # This ID can be 'product_id' or '_id'
        new_stock: float # Changed to float to match inventory manager
    ):
        """
        Update product stock level.
        Uses the robust get_product logic to find the item first.
        
        Args:
            merchant_id: Merchant identifier
            product_id: Product identifier (string _id or string product_id)
            new_stock: New stock quantity
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]
        if new_stock < 0:
             raise ValueError("Stock quantity cannot be negative")

        try:
            # First, find the product to get its *actual* _id
            product_doc = await self.get_product(merchant_id, product_id)
            if not product_doc:
                logger.error(f"Product not found for stock update: {product_id}")
                raise ValueError(f"No product document matched for merchant={merchant_id}, id={product_id}")
            
            # Get the actual MongoDB _id for the update
            actual_bson_id = ObjectId(product_doc["_id"]) # We know _id is a string from get_product

            result = await inventory.update_one(
                {"merchant_id": merchant_id, "_id": actual_bson_id},
                {
                    "$set": {
                        "stock_qty": new_stock, # Assumes dashboard uses 'stock_qty'
                        "updated_at": datetime.now(timezone.utc)
                    }
                }
            )
            return result.modified_count > 0
        except Exception as e:
            logger.error(f"Error updating product stock: {e}", exc_info=True)
            raise

    async def update_product(
        self,
        merchant_id: str,
        product_id: str, # This ID can be 'product_id' or '_id'
        updates: Dict
    ) -> bool:
        """
        Update product fields (name, price, category, description, etc.).
        Returns True if a document was modified.
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]
        try:
            # First, find the product to get its *actual* _id
            product_doc = await self.get_product(merchant_id, product_id)
            if not product_doc:
                logger.error(f"Product not found for update: {product_id}")
                raise ValueError(f"No product document matched for merchant={merchant_id}, id={product_id}")

            actual_bson_id = ObjectId(product_doc["_id"])
                
            result = await inventory.update_one(
                {"merchant_id": merchant_id, "_id": actual_bson_id},
                {"$set": updates}
            )
            return result.modified_count > 0
        except Exception as e:
            logger.error(f"Error updating product: {e}", exc_info=True)
            return False

    async def get_all_products(self, merchant_id: str) -> List[Dict]:
        """
        Get all products for a merchant.

        Args:
            merchant_id: Merchant identifier

        Returns:
            List of product dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]

        try:
            cursor = inventory.find({"merchant_id": merchant_id})
            items = await cursor.to_list(length=1000) # Example limit
            # Convert ObjectId to string for JSON serialization
            for doc in items:
                if doc.get("_id") is not None:
                    doc["_id"] = str(doc["_id"])
            return items
        except Exception as e:
            logger.error(f"Error retrieving all products: {e}")
            return []

    async def add_product(self, product: Dict) -> str:
        """
        Add a new product document to inventory. Returns inserted _id as string.
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]
        try:
            result = await inventory.insert_one(product)
            return str(result.inserted_id)
        except Exception as e:
            logger.error(f"Error adding product: {e}", exc_info=True)
            raise

    async def get_low_stock_products(
        self,
        merchant_id: str,
        threshold: float = 10 # Changed to float
    ) -> List[Dict]:
        """
        Get products below stock threshold.

        Args:
            merchant_id: Merchant identifier
            threshold: Stock threshold level

        Returns:
            List of low-stock product dictionaries
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        inventory = self.db["products"]

        try:
            # --- FIX: Query 'stock_qty' field ---
            cursor = inventory.find({
                "merchant_id": merchant_id,
                "stock_qty": {"$lte": threshold} # Assumes dashboard uses 'stock_qty'
            })
            items = await cursor.to_list(length=1000) # Example limit
            for doc in items:
                if doc.get("_id") is not None:
                    doc["_id"] = str(doc["_id"])
            return items
        except Exception as e:
            logger.error(f"Error retrieving low stock products: {e}")
            return []

    # ========== DASHBOARD HELPERS ==========
    async def get_messages(self, filters: Dict, limit: int = 25) -> List[Dict]:
        """
        Retrieve recent messages summary for dashboard.
        Strategy: fetch recent conversations for merchant and return last message per conversation.
        Optional filter: user_phone
        """
        if self.db is None: raise RuntimeError("Database not initialized")
        conversations = self.db["conversations"]
        try:
            query: Dict = {}
            merchant_id = filters.get("merchant_id")
            if merchant_id:
                query["merchant_id"] = merchant_id
            user_phone = filters.get("user_phone")
            if user_phone:
                query["customer_phone"] = user_phone

            # Sort by updated_at if available, else created_at
            cursor = conversations.find(query).sort("updated_at", -1).limit(max(limit, 1))
            items = await cursor.to_list(length=limit)
            messages: List[Dict] = []
            for doc in items:
                msgs = doc.get("messages", [])
                if msgs:
                    last = msgs[-1]
                    merged = {
                        "conversation_id": doc.get("conversation_id"),
                        "merchant_id": doc.get("merchant_id"),
                        "customer_phone": doc.get("customer_phone"),
                        **last
                    }
                    messages.append(merged)
            return messages
        except Exception as e:
            logger.error(f"Error retrieving dashboard messages: {e}")
            return []

    async def get_overview_stats(self, merchant_id: Optional[str] = None) -> Dict:
        """
        Compute overview stats for dashboard, including:
        - total_products, total_orders, total_conversations, today_messages
        - orders_by_day (last 7 days)
        - low_stock_count (threshold from merchant or default 10)
        - top_categories (by inventory item count)
        """
        if self.db is None:
            raise RuntimeError("Database not initialized")
        try:
            # --- FIX: Point to 'products' collection ---
            inventory = self.db["products"]
            orders = self.db["orders"]
            conversations = self.db["conversations"]
            merchants = self.db["merchants"]

            inv_query = {"merchant_id": merchant_id} if merchant_id else {}
            ord_query = {"merchant_id": merchant_id} if merchant_id else {}
            conv_query = {"merchant_id": merchant_id} if merchant_id else {}

            total_products = await inventory.count_documents(inv_query)
            total_orders = await orders.count_documents(ord_query)
            total_conversations = await conversations.count_documents(conv_query)

            # Today messages approximation: count conversations updated today
            today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
            today_msgs = await conversations.count_documents({**conv_query, "updated_at": {"$gte": today_start}})

            # Orders by day (last 7 days)
            seven_days_ago = today_start - timedelta(days=6)
            pipeline = [
                {"$match": {**ord_query, "created_at": {"$gte": seven_days_ago.isoformat()}}},
                {"$group": {
                    "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": {"$dateFromString": {"dateString": "$created_at"}}}},
                    "count": {"$sum": 1}
                }},
                {"$sort": {"_id": 1}}
            ]
            orders_by_day_docs = await orders.aggregate(pipeline).to_list(length=30)
            orders_by_day = [{"date": d.get("_id"), "count": d.get("count", 0)} for d in orders_by_day_docs]

            # Low stock count
            threshold = 10.0
            if merchant_id:
                m = await merchants.find_one({"merchant_id": merchant_id})
                if m and m.get("low_stock_threshold") is not None:
                    try:
                        threshold = float(m.get("low_stock_threshold"))
                    except (ValueError, TypeError):
                        pass
            # --- FIX: Query 'stock_qty' field ---
            low_stock_count = await inventory.count_documents({**inv_query, "stock_qty": {"$lte": threshold}})

            # Top categories (by item count, excluding null/empty)
            cat_pipeline = [
                {"$match": {**inv_query, "category": {"$ne": None}}},
                {"$group": {"_id": "$category", "count": {"$sum": 1}}},
                {"$sort": {"count": -1}},
                {"$limit": 5}
            ]
            cat_docs = await inventory.aggregate(cat_pipeline).to_list(length=5)
            top_categories = [{"category": d.get("_id"), "count": d.get("count", 0)} for d in cat_docs]

            return {
                "total_products": total_products,
                "total_orders": total_orders,
                "total_conversations": total_conversations,
                "today_messages": today_msgs,
                "orders_by_day": orders_by_day,
                "low_stock_count": low_stock_count,
                "top_categories": top_categories,
            }
        except Exception as e:
            logger.error(f"Error computing overview stats: {e}")
            return {
                "total_products": 0,
                "total_orders": 0,
                "total_conversations": 0,
                "today_messages": 0,
                "orders_by_day": [],
                "low_stock_count": 0,
                "top_categories": [],
            }

    # ========== KNOWLEDGE BASE METHODS (v1.0 - deprecated?) ==========
    # These might be superseded by the RAG vector store managed by ai_pipeline.py

    # async def store_knowledge_entry(self, entry: Dict): ...
    # async def get_knowledge_entries(self, merchant_id: str) -> List[Dict]: ...

    async def close(self):
        """Close database connection."""
        if self.client:
            self.client.close()
            logger.info("Database connection closed")
            self._initialized = False # Mark as not initialized
            self.db = None
            self.client = None


# Global database instance (lazy initialization)
_db_instance: Optional[Database] = None
_db_lock = asyncio.Lock() # Added lock for thread safety


async def get_db() -> Database:
    """
    Get or create global database instance (async safe).

    Returns:
        Database instance
    """
    global _db_instance
    # Check without lock first for performance
    if _db_instance is None:
         async with _db_lock:
             # Double check after acquiring lock
             if _db_instance is None:
                 _db_instance = Database()
                 # Implicitly initialized when first needed
    return _db_instance


async def init_db() -> Database:
    """
    Initialize database connection and indexes.
    Call from FastAPI startup event. Ensures initialization only happens once.

    Returns:
        Initialized Database instance
    """
    db = await get_db() # Use async getter
    # Use the internal flag to ensure initialize() runs only once
    if not db._initialized:
        await db.initialize()
    return db


async def close_db():
    """
    Close database connection.
    Call from FastAPI shutdown event.   
    """
    db = await get_db() # Use async getter
    # Check if initialized before closing
    if db._initialized and db.client:
        await db.close()
        # Reset instance so next startup re-initializes cleanly
        global _db_instance
        _db_instance = None


