"""
knowledge_detector.py (Enhanced v2.1)
RAG-based knowledge retrieval with async-safe Chroma calls.
Manages Chroma vector database and LangChain integration.
"""

from typing import Dict, List, Optional, Any
from datetime import datetime, timezone
import logging
import os
import asyncio
import re

from langchain_huggingface import HuggingFaceEmbeddings
from langchain_community.vectorstores import Chroma
from langchain_text_splitters import RecursiveCharacterTextSplitter # Updated
from langchain_core.documents import Document # Updated
from ai_pipeline import get_pipeline  # Import pipeline getter

logger = logging.getLogger(__name__)


class KnowledgeDetector:
    def __init__(self, db_module, chroma_persist_dir: Optional[str] = None):
        self.db = db_module
        self.persist_dir = chroma_persist_dir or os.getenv("CHROMA_PERSIST_DIR", "./data/chroma")

        self.embeddings = HuggingFaceEmbeddings(model_name="sentence-transformers/all-MiniLM-L6-v2")

        self._collections: Dict[str, Chroma] = {}

        self.text_splitter = RecursiveCharacterTextSplitter(chunk_size=500, chunk_overlap=50)

        logger.info("KnowledgeDetector initialized with RAG capabilities")

    async def run_blocking(self, func, *args, **kwargs):
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, lambda: func(*args, **kwargs))

    def _sanitize_merchant_id(self, merchant_id: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]", "_", merchant_id)

    def _get_collection_sync(self, merchant_id: str) -> Chroma:
        if merchant_id not in self._collections:
            safe_id = self._sanitize_merchant_id(merchant_id)
            collection_name = f"merchant_{safe_id}"
            persist_path = os.path.join(self.persist_dir, collection_name)
            self._collections[merchant_id] = Chroma(
                collection_name=collection_name,
                embedding_function=self.embeddings,
                persist_directory=persist_path
            )
            # Lower verbosity: initialize log once per merchant, as debug
            logger.debug(f"Initialized Chroma collection for merchant {merchant_id}")
        return self._collections[merchant_id]

    async def _get_collection(self, merchant_id: str) -> Chroma:
        return await self.run_blocking(self._get_collection_sync, merchant_id)

    async def search_knowledge(self, merchant_id: str, query: str, top_k: int = 3) -> Optional[str]:
        try:
            collection = await self._get_collection(merchant_id)
            results = await self.run_blocking(collection.similarity_search, query, k=top_k)
            if not results:
                return None
            context_parts = []
            for idx, doc in enumerate(results, 1):
                context_parts.append(f"{idx}. {doc.page_content}")
                metadata = doc.metadata or {}
                if metadata.get("product_name"):
                    context_parts.append(f"   (Product: {metadata['product_name']})")
                if metadata.get("order_count"):
                    context_parts.append(f"   (Ordered {metadata['order_count']} times)")
            return "\n".join(context_parts)
        except Exception as e:
            logger.error(f"Error searching knowledge base: {e}", exc_info=True)
            return None

    async def index_product_catalog(self, merchant_id: str):
        try:
            products = await self.db.get_all_products(merchant_id)
            if not products:
                logger.warning(f"No products found for merchant {merchant_id}")
                return

            documents = []
            for product in products:
                text = (
                    f"Product: {product['product_name']}\n"
                    f"Price: Rs.{product['price']:.2f} per {product.get('unit', 'piece')}\n"
                    f"Stock: {product.get('stock', 0)} {product.get('unit', 'pieces')}\n"
                )
                if product.get("description"):
                    text += f"Description: {product['description']}\n"
                if product.get("category"):
                    text += f"Category: {product['category']}\n"
                doc = Document(
                    page_content=text,
                    metadata={
                        "product_id": product["product_id"],
                        "product_name": product["product_name"],
                        "price": product["price"],
                        "stock": product.get("stock", 0),
                        "type": "product",
                        "indexed_at": datetime.now(timezone.utc).isoformat()
                    }
                )
                documents.append(doc)

            collection = await self._get_collection(merchant_id)
            await self.run_blocking(collection.add_documents, documents)
            await self.run_blocking(collection.persist)
            logger.info(f"Indexed {len(documents)} products for merchant {merchant_id}")
        except Exception as e:
            logger.error(f"Error indexing product catalog: {e}", exc_info=True)

    async def update_context_after_order(self, order_data: Dict):
        try:
            merchant_id = order_data["merchant_id"]
            collection = await self._get_collection(merchant_id)
            order_text = (
                f"Order {order_data['order_id']} by customer.\n"
                f"Status: {order_data['status']}\n"
                f"Total: Rs.{order_data['total_amount']:.2f}\n"
                f"Items: {order_data['item_count']}\n"
            )
            for item in order_data["items"]:
                order_text += f"- {item['product_name']}: {item['quantity']} {item.get('unit', 'pcs')}\n"
            doc = Document(
                page_content=order_text,
                metadata={
                    "order_id": order_data["order_id"],
                    "customer_phone": order_data["customer_phone"],
                    "type": "order",
                    "status": order_data["status"],
                    "total_amount": order_data["total_amount"],
                    "indexed_at": datetime.now(timezone.utc).isoformat()
                }
            )
            await self.run_blocking(collection.add_documents, [doc])

            for item in order_data["items"]:
                await self._update_product_order_stats(
                    merchant_id=merchant_id,
                    product_id=item["product_id"],
                    product_name=item["product_name"]
                )
            await self.run_blocking(collection.persist)
            logger.info(f"Updated knowledge base with order {order_data['order_id']}")
        except Exception as e:
            logger.error(f"Error updating context after order: {e}", exc_info=True)

    async def _update_product_order_stats(self, merchant_id: str, product_id: str, product_name: str):
        try:
            order_count = await self.db.orders.count_documents({
                "merchant_id": merchant_id,
                "items.product_id": product_id
            })
            product_metadata = await self.db.get_collection("product_metadata")
            await product_metadata.update_one(
                {"merchant_id": merchant_id, "product_id": product_id},
                {
                    "$set": {
                        "product_name": product_name,
                        "order_count": order_count,
                        "updated_at": datetime.now(timezone.utc)
                    }
                },
                upsert=True
            )
        except Exception as e:
            logger.error(f"Error updating product order stats: {e}", exc_info=True)

    async def add_custom_knowledge(self, merchant_id: str, knowledge_text: str, metadata: Optional[Dict] = None):
        try:
            chunks = self.text_splitter.split_text(knowledge_text)
            collection = await self._get_collection(merchant_id)
            documents = []
            for idx, chunk in enumerate(chunks):
                merged_metadata = dict(metadata) if metadata else {}
                merged_metadata.update({
                    "type": "custom_knowledge",
                    "chunk_index": idx,
                    "indexed_at": datetime.now(timezone.utc).isoformat()
                })
                doc = Document(page_content=chunk, metadata=merged_metadata)
                documents.append(doc)
            await self.run_blocking(collection.add_documents, documents)
            await self.run_blocking(collection.persist)
            logger.info(f"Added {len(documents)} knowledge chunks for merchant {merchant_id}")
        except Exception as e:
            logger.error(f"Error adding custom knowledge: {e}", exc_info=True)

    async def reindex_all(self, merchant_id: str):
        logger.info(f"Starting full reindex for merchant {merchant_id}")

        if merchant_id in self._collections:
            collection = self._collections.pop(merchant_id)
            await self.run_blocking(collection.delete_collection)
            logger.info(f"Cleared vector store for merchant {merchant_id}")

        collection = await self._get_collection(merchant_id)

        await self.index_product_catalog(merchant_id)

        recent_orders = await self.db.get_orders_by_merchant(merchant_id, limit=100)
        for order in recent_orders:
            await self.update_context_after_order(order)

        knowledge_entries = await self.db.get_knowledge_entries(merchant_id)
        for entry in knowledge_entries:
            knowledge_text = entry.get("content") or entry.get("text") or ""
            await self.add_custom_knowledge(
                merchant_id=merchant_id,
                knowledge_text=knowledge_text,
                metadata={"entry_id": entry.get("entry_id")}
            )
        logger.info(f"Completed full reindex for merchant {merchant_id}")

    async def get_popular_products(self, merchant_id: str, limit: int=5) -> List[Dict]:
        product_metadata = await self.db.get_collection("product_metadata")
        cursor = product_metadata.find({"merchant_id": merchant_id}).sort("order_count", -1).limit(limit)
        products = []
        async for doc in cursor:
            products.append(doc)
        return products

    def close(self):
        """Close all vector store collections."""
        for merchant_id in list(self._collections.keys()):
            try:
                # Newer Chroma versions persist automatically
                # No need to call .persist() explicitly
                logger.info(f"Closed collection for merchant {merchant_id}")
                del self._collections[merchant_id]
            except Exception as e:
                logger.warning(f"Error closing collection {merchant_id}: {e}")
        
        logger.info("All vector store collections closed")



# Global knowledge detector instance (initialize in app startup)
knowledge_detector: Optional[KnowledgeDetector] = None


# --- Knowledge Status Helper ---
async def get_knowledge_status(merchant_id: str) -> Dict[str, Any]:
    """
    Get current knowledge status for the shared vector store held by the AI pipeline.

    Args:
        merchant_id: Merchant identifier (context/logging only)

    Returns:
        Dict with status, document count, collection name, and last_synced time.
    """
    logger.info(f"Checking knowledge status for merchant context: {merchant_id}")
    doc_count = -1  # Default unknown
    status = "unknown"
    collection_name = "N/A"
    error_msg = None
    last_synced = datetime.now(timezone.utc).isoformat()

    try:
        pipeline = get_pipeline()
        vector_store = getattr(pipeline, "vectorstore", None)

        if vector_store:
            status = "active"
            collection_name = getattr(
                vector_store,
                "_collection_name",
                getattr(vector_store, "collection_name", "shared_knowledge")
            )

            try:
                # Chroma-specific: access protected _collection for count. Run in thread to avoid blocking loop.
                if hasattr(vector_store, "_collection") and vector_store._collection is not None:
                    doc_count = await asyncio.to_thread(vector_store._collection.count)
                    logger.debug(f"Vector store document count: {doc_count}")
                else:
                    logger.warning("Vector store present but '_collection' missing or None.")
                    status = "warning_no_collection_access"
            except Exception as count_e:
                logger.error(f"Error getting document count from vector store: {count_e}", exc_info=True)
                status = "error_getting_count"
                error_msg = f"Error counting documents: {count_e}"
        else:
            status = "inactive"
            logger.warning("Vector store not initialized when checking knowledge status.")

    except Exception as e:
        logger.error(f"Error accessing AI pipeline or vector store for knowledge status: {e}", exc_info=True)
        status = "error"
        error_msg = f"Error accessing pipeline/vectorstore: {e}"

    return {
        "merchant_id": merchant_id,
        "knowledge_documents": doc_count,
        "last_synced": last_synced,
        "status": status,
        "collection_name": collection_name,
        "error": error_msg,
    }
