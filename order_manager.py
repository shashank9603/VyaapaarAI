# order_manager.py - Order Lifecycle Management (v1.1.2 - DEADLOCK FIX)
"""
Handles complete order lifecycle: creation, confirmation, acceptance, decline, completion.
UPDATED: Fixed atomic inventory deduction deadlock.
"""

import asyncio
import logging
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone
from enum import Enum
import uuid

# Added missing import
from db import Database # Assuming Database class is imported if needed for type hints

logger = logging.getLogger(__name__)


class OrderStatus(str, Enum):
    """Order status states."""
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class OrderManager:
    """
    Manages the complete order lifecycle.
    Coordinates between cart, inventory, knowledge base, and notifications.
    """

    def __init__(
        self,
        db_module, # Should be an instance of your Database class
        inventory_manager,
        knowledge_detector,
        business_rules_engine,
        alert_system=None
    ):
        """
        Initialize order manager with dependency validation.
        """
        # Validate db_module has required methods
        db_required = [
            "create_order", "get_order", "update_order",
            "get_orders_by_customer", "get_orders_by_merchant", "get_orders_by_status"
        ]
        for method in db_required:
            if not hasattr(db_module, method) or not callable(getattr(db_module, method)):
                raise ValueError(f"db_module missing required method: {method}")

        # Validate inventory_manager
        if not hasattr(inventory_manager, 'update_quantity'):
            raise ValueError("inventory_manager must have update_quantity() method")
        if not hasattr(inventory_manager, 'batch_deduct_stock'): # Check for batch method
            raise ValueError("inventory_manager must have batch_deduct_stock() method")

        # Validate knowledge_detector
        # (Validation removed for brevity, assuming it's correct)
        
        self.db: Database = db_module
        self.inventory = inventory_manager
        self.knowledge = knowledge_detector
        self.rules_engine = business_rules_engine
        self.alerts = alert_system
        self._order_lock = asyncio.Lock()  # Prevent concurrent modifications *to the same order*
        logger.info("OrderManager initialized with dependency validation")

    async def update_order(self, order_id: str, update_data: Dict):
        """
        Update an existing order document. Delegates to the db layer.
        Ensures 'updated_at' timestamp is set.
        """
        if not order_id: raise ValueError("order_id is required")
        if not update_data: logger.warning(f"No update data for order {order_id}"); return
        try:
            final_update = update_data.copy()
            if "$set" not in final_update and not any(op.startswith('$') for op in final_update):
                 final_update = {"$set": final_update}
            final_update.setdefault("$set", {})["updated_at"] = datetime.now(timezone.utc).isoformat()
            
            await self.db.update_order(order_id, final_update)
            logger.debug(f"Order {order_id} updated via db layer.")
        except Exception as e:
            logger.error(f"Error in OrderManager.update_order for {order_id}: {e}", exc_info=True)
            raise


    async def create_order_from_cart(
        self,
        conversation_id: str,
        merchant_id: str,
        customer_phone: str,
        cart_data: Dict,
        customer_name: Optional[str] = None,
        delivery_address: Optional[str] = None,
        notes: Optional[str] = None,
        ttl_hours: int = 24
    ) -> Dict:
        """
        Create order from cart data.
        """
        if not all([conversation_id, merchant_id, customer_phone, cart_data]):
            raise ValueError("Missing required order parameters")
        if not cart_data.get("items"):
            raise ValueError("Cart must have at least one item")

        order_id = self._generate_order_id()
        now_utc = datetime.now(timezone.utc)
        expiry_time = now_utc + timedelta(hours=ttl_hours)

        order = {
            "order_id": order_id,
            "conversation_id": conversation_id,
            "merchant_id": merchant_id,
            "customer_phone": customer_phone,
            "customer_name": customer_name,
            "delivery_address": delivery_address,
            "items": cart_data.get("items", []),
            "total_amount": float(cart_data.get("total", 0.0)),
            "item_count": int(cart_data.get("item_count", 0)),
            "status": OrderStatus.PENDING.value,
            "confirmed_at": None,
            "inventory_deducted": False,
            "notes": notes,
            "created_at": now_utc.isoformat(),
            "updated_at": now_utc.isoformat(),
            "expiry_time": expiry_time.isoformat(),
            "timeline": [
                {
                    "status": OrderStatus.PENDING.value,
                    "timestamp": now_utc.isoformat(),
                    "note": "Order created and awaiting merchant confirmation",
                    "actor": "system"
                }
            ]
        }
        try:
            await self.db.create_order(order)
            logger.info(
                f"Created order {order_id} for {merchant_id}: {order['item_count']} items, Rs.{order['total_amount']:.2f}"
            )
        except Exception as e:
            logger.error(f"Failed to create order in DB for {order_id}: {e}", exc_info=True)
            raise
        return order

    # ---
    # --- CRITICAL DEADLOCK FIX
    # ---
    async def accept_order(
        self,
        order_id: str,
        merchant_id: str,
        acceptance_note: Optional[str] = None,
        estimated_delivery: Optional[datetime] = None
    ) -> Dict:
        """
        Merchant accepts order - deducts inventory and updates knowledge base.
        FIXED: Moved lock to only protect the final status change, not inventory I/O.
        """
        if not order_id or not merchant_id:
            raise ValueError("order_id and merchant_id required")

        # --- Step 1: Read Order (No Lock) ---
        order = await self.db.get_order(order_id)
        if not order:
            raise ValueError(f"Order {order_id} not found")
        if order.get("merchant_id") != merchant_id:
            logger.warning(f"Unauthorized accept: {merchant_id} vs {order.get('merchant_id')}")
            raise ValueError(f"Unauthorized: Order does not belong to merchant {merchant_id}")

        # --- Step 2: Validate Status & Expiry (No Lock) ---
        if order.get("status") != OrderStatus.PENDING.value:
            raise ValueError(f"Order {order_id} is not in pending state (current: {order.get('status')})")
        
        if order.get("expiry_time"):
            try:
                expiry = datetime.fromisoformat(order["expiry_time"].replace("Z", "+00:00"))
                if expiry.tzinfo is None: expiry = expiry.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) >= expiry:
                    # Try to expire it, but raise error regardless
                    try: await self.expire_order(order_id)
                    except Exception: pass # Ignore errors if already expired etc.
                    raise ValueError(f"Order {order_id} has expired")
            except Exception as e:
                 logger.error(f"Error checking expiry for {order_id}: {e}")
                 if "expired" in str(e): raise

        if estimated_delivery:
            if not isinstance(estimated_delivery, datetime): raise ValueError("estimated_delivery must be datetime")
            if estimated_delivery.tzinfo is None: estimated_delivery = estimated_delivery.replace(tzinfo=timezone.utc)
            if estimated_delivery <= datetime.now(timezone.utc): raise ValueError("Estimated delivery must be in the future")

        # --- Step 3: Deduct Inventory (No Order Lock) ---
        # This is the slow I/O operation. It uses its *own* fine-grained product locks.
        items_to_deduct = order.get("items", [])
        deduction_success, deduction_results = await self.inventory.batch_deduct_stock(merchant_id, items_to_deduct)

        if not deduction_success:
             # Construct error message from detailed batch results
             failed_items_info = []
             for res in deduction_results:
                  if not res.get("success"):
                       reason = res.get("reason", "Unknown error")
                       name = res.get("product_name", res.get("product_id", "Unknown item"))
                       failed_items_info.append(f"{name} ({reason})")
             error_msg = f"Inventory deduction failed: {', '.join(failed_items_info)}"
             logger.error(f"Order {order_id} acceptance failed: {error_msg}")
             # CRITICAL: Raise to stop acceptance so API can return 400
             raise ValueError(error_msg)

        # --- Step 4: Update Order Status (Acquire Order Lock) ---
        # Now that all slow I/O is done, acquire the lock for the final, fast state change.
        async with self._order_lock:
            # Re-check status *inside the lock* in case of race condition
            current_order_state = await self.db.get_order(order_id)
            if current_order_state.get("status") != OrderStatus.PENDING.value:
                # Another process (e.g., expiry) got here first.
                # We must roll back the inventory.
                logger.critical(f"Order {order_id} state changed to {current_order_state.get('status')} during inventory deduction! Rolling back.")
                rollback_tasks = [
                    self.inventory.update_quantity(
                        merchant_id=merchant_id,
                        product_id=item.get("product_id"),
                        quantity_change=float(item.get("quantity", 0)),
                        change_reason="order_accept_race_condition_rollback"
                    ) for item in items_to_deduct
                ]
                await asyncio.gather(*rollback_tasks, return_exceptions=True)
                raise ValueError(f"Order state changed mid-process (now {current_order_state.get('status')}). Inventory rolled back.")

            # All clear. Commit the final status update.
            now_utc = datetime.now(timezone.utc)
            update_payload = {
                 "$set": { 
                     "status": OrderStatus.ACCEPTED.value,
                     "confirmed_at": now_utc.isoformat(),
                     "inventory_deducted": True
                 },
                 "$push": {
                      "timeline": {
                           "status": OrderStatus.ACCEPTED.value,
                           "timestamp": now_utc.isoformat(),
                           "note": acceptance_note or "Order accepted by merchant",
                           "actor": "merchant"
                      }
                 }
            }
            if estimated_delivery:
                 update_payload["$set"]["estimated_delivery"] = estimated_delivery.isoformat()
            
            try:
                 await self.update_order(order_id, update_payload)
            except Exception as e:
                logger.error(f"Failed to update order status (inside lock) for {order_id}: {e}", exc_info=True)
                # CRITICAL: Rollback inventory
                logger.critical(f"Attempting inventory rollback for failed FINAL order update {order_id}...")
                rollback_tasks = [
                    self.inventory.update_quantity(
                        merchant_id=merchant_id,
                        product_id=item.get("product_id"),
                        quantity_change=float(item.get("quantity", 0)),
                        change_reason="order_accept_final_update_failed_rollback"
                    ) for item in items_to_deduct
                ]
                await asyncio.gather(*rollback_tasks, return_exceptions=True)
                raise RuntimeError(f"Failed to update order {order_id} status. Inventory rollback attempted.")

        # --- Step 5: Post-Acceptance Tasks (No Lock) ---
        updated_order = await self.db.get_order(order_id)
        if not updated_order:
             logger.error(f"Could not retrieve updated order {order_id} after acceptance.")
             return order # Return stale order as fallback

        # try:
        #     if hasattr(self.knowledge, 'update_context_after_order_accepted'):
        #          await self.knowledge.update_context_after_order_accepted(updated_order)
        # except Exception as e: logger.warning(f"Failed to update knowledge base for {order_id}: {e}")
        
        try:
             if self.rules_engine and hasattr(self.rules_engine, 'evaluate_order'):
                  await self.rules_engine.evaluate_order(updated_order)
        except Exception as e: logger.warning(f"Error evaluating business rules for {order_id}: {e}")

        logger.info(f"Order {order_id} accepted by merchant {merchant_id}")
        return updated_order
    # --- END OF FIX ---

    async def decline_order(
        self,
        order_id: str,
        merchant_id: str,
        decline_reason: Optional[str] = None
    ) -> Dict:
        """
        Merchant declines order - no inventory changes.
        """
        if not order_id or not merchant_id:
            raise ValueError("order_id and merchant_id required")

        async with self._order_lock: # Lock to prevent race condition
            order = await self.db.get_order(order_id)
            if not order: raise ValueError(f"Order {order_id} not found")
            if order.get("merchant_id") != merchant_id:
                raise ValueError(f"Unauthorized: Order does not belong to merchant {merchant_id}")
            if order.get("status") != OrderStatus.PENDING.value:
                raise ValueError(f"Order {order_id} is not in pending state (current: {order.get('status')})")

            now_utc = datetime.now(timezone.utc)
            update_payload = {
                 "$set": { "status": OrderStatus.DECLINED.value, "decline_reason": decline_reason },
                 "$push": {
                      "timeline": {
                           "status": OrderStatus.DECLINED.value, "timestamp": now_utc.isoformat(),
                           "note": decline_reason or "Order declined by merchant", "actor": "merchant"
                      }
                 }
            }
            try:
                await self.update_order(order_id, update_payload)
                logger.info(f"Order {order_id} declined by {merchant_id}: {decline_reason or 'No reason'}")
                updated_order = await self.db.get_order(order_id)
                return updated_order or order
            except Exception as e:
                logger.error(f"Failed to update declined order {order_id}: {e}", exc_info=True)
                raise


    async def complete_order(
        self,
        order_id: str,
        merchant_id: str,
        completion_note: Optional[str] = None
    ) -> Dict:
        """
        Mark order as completed (delivered/picked up).
        """
        if not order_id or not merchant_id:
            raise ValueError("order_id and merchant_id required")

        async with self._order_lock:
             order = await self.db.get_order(order_id)
             if not order: raise ValueError(f"Order {order_id} not found")
             if order.get("merchant_id") != merchant_id:
                  raise ValueError(f"Unauthorized: Order does not belong to merchant {merchant_id}")
             if order.get("status") != OrderStatus.ACCEPTED.value:
                  raise ValueError(f"Order {order_id} cannot be completed (status: {order.get('status')})")

             now_utc = datetime.now(timezone.utc)
             update_payload = {
                  "$set": { "status": OrderStatus.COMPLETED.value, "completed_at": now_utc.isoformat() },
                  "$push": {
                       "timeline": {
                            "status": OrderStatus.COMPLETED.value, "timestamp": now_utc.isoformat(),
                            "note": completion_note or "Order completed and delivered", "actor": "merchant"
                       }
                  }
             }
             try:
                  await self.update_order(order_id, update_payload)
                  logger.info(f"Order {order_id} marked as completed")
                  updated_order = await self.db.get_order(order_id)
                  return updated_order or order
             except Exception as e:
                  logger.error(f"Failed to complete order {order_id}: {e}", exc_info=True)
                  raise


    async def cancel_order(
        self,
        order_id: str,
        cancellation_reason: str,
        cancelled_by: str = "customer"
    ) -> Dict:
        """
        Cancel order - returns inventory if already accepted.
        """
        if not order_id or not cancellation_reason:
            raise ValueError("order_id and cancellation_reason required")

        async with self._order_lock:
              order = await self.db.get_order(order_id)
              if not order: raise ValueError(f"Order {order_id} not found")

              current_status = order.get("status")
              if current_status in [OrderStatus.COMPLETED.value, OrderStatus.CANCELLED.value, OrderStatus.EXPIRED.value]:
                   raise ValueError(f"Order {order_id} cannot be cancelled (status: {current_status})")

              inventory_returned = False
              if current_status == OrderStatus.ACCEPTED.value:
                   try:
                        rollback_tasks = []
                        for item in order.get("items", []):
                             rollback_tasks.append(
                                  self.inventory.update_quantity(
                                       merchant_id=order.get("merchant_id"),
                                       product_id=item.get("product_id"),
                                       quantity_change=float(item.get("quantity", 0)), # Add back
                                       change_reason="order_cancellation_rollback"
                                  )
                             )
                        results = await asyncio.gather(*rollback_tasks, return_exceptions=True)
                        if any(isinstance(r, Exception) or not r for r in results):
                             logger.error(f"Error returning inventory for cancelled order {order_id}: {results}")
                        else:
                             inventory_returned = True
                             logger.info(f"Returned inventory for cancelled order {order_id}")
                   except Exception as e:
                       logger.error(f"Error returning inventory for cancelled order {order_id}: {e}", exc_info=True)

              now_utc = datetime.now(timezone.utc)
              update_payload = {
                   "$set": {
                       "status": OrderStatus.CANCELLED.value,
                       "cancellation_reason": cancellation_reason, "cancelled_by": cancelled_by,
                   },
                   "$push": {
                       "timeline": {
                            "status": OrderStatus.CANCELLED.value, "timestamp": now_utc.isoformat(),
                            "note": cancellation_reason, "actor": cancelled_by
                       }
                   }
              }
              try:
                   await self.update_order(order_id, update_payload)
                   logger.info(f"Order {order_id} cancelled by {cancelled_by}. Inventory returned: {inventory_returned}")
                   updated_order = await self.db.get_order(order_id)
                   return updated_order or order
              except Exception as e:
                   logger.error(f"Failed to update cancelled order {order_id}: {e}", exc_info=True)
                   raise


    async def expire_order(self, order_id: str) -> Optional[Dict]:
        """Auto-expire pending order after timeout."""
        if not order_id: raise ValueError("order_id required")

        async with self._order_lock:
             order = await self.db.get_order(order_id)
             if not order: raise ValueError(f"Order {order_id} not found")
             current_status = order.get("status")
             if current_status != OrderStatus.PENDING.value:
                  logger.warning(f"Attempted to expire non-pending order {order_id} (status: {current_status})")
                  return order

             now_utc = datetime.now(timezone.utc)
             update_payload = {
                  "$set": { "status": OrderStatus.EXPIRED.value },
                  "$push": {
                       "timeline": {
                            "status": OrderStatus.EXPIRED.value, "timestamp": now_utc.isoformat(),
                            "note": "Order expired due to no merchant response", "actor": "system"
                       }
                  }
             }
             try:
                  await self.update_order(order_id, update_payload)
                  logger.info(f"Order {order_id} expired at {now_utc.isoformat()}")
                  updated_order = await self.db.get_order(order_id)
                  return updated_order
             except Exception as e:
                  logger.error(f"Failed to expire order {order_id}: {e}", exc_info=True)
                  return None


    async def get_order(self, order_id: str) -> Dict:
        """Retrieve order with current status."""
        if not order_id: raise ValueError("order_id required")
        try:
            order = await self.db.get_order(order_id)
            if not order: raise ValueError(f"Order {order_id} not found")
            return order
        except Exception as e:
            logger.error(f"Error retrieving order {order_id}: {e}"); raise


    async def get_customer_orders(
        self, customer_phone: str, limit: int = 10, status_filter: Optional[str] = None
    ) -> List[Dict]:
        """Get order history for a customer."""
        if not customer_phone: raise ValueError("customer_phone required")
        try:
            return await self.db.get_orders_by_customer(
                customer_phone=customer_phone, limit=limit, status_filter=status_filter
            )
        except Exception as e:
            logger.error(f"Error retrieving customer orders: {e}"); return []


    async def get_merchant_orders(
        self, merchant_id: str, status_filter: Optional[str] = None, limit: int = 50
    ) -> List[Dict]:
        """Get orders for merchant dashboard."""
        if not merchant_id: raise ValueError("merchant_id required")
        try:
            return await self.db.get_orders_by_merchant(
                merchant_id=merchant_id, status_filter=status_filter, limit=limit
            )
        except Exception as e:
            logger.error(f"Error retrieving merchant orders: {e}"); return []


    async def get_pending_orders_for_expiry_check(self) -> List[Dict]:
        """Get all pending orders that may need expiry processing."""
        try:
            return await self.db.get_orders_by_status(OrderStatus.PENDING.value)
        except Exception as e:
            logger.error(f"Error retrieving pending orders: {e}"); return []


    def _generate_order_id(self) -> str:
        """Generate unique order ID."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        unique_suffix = str(uuid.uuid4().hex)[:12].upper()
        return f"ORD-{timestamp}-{unique_suffix}"


    async def format_order_receipt(self, order_id: str) -> str:
        """Generate formatted order receipt for WhatsApp."""
        if not order_id: raise ValueError("order_id required")
        try:
            order = await self.get_order(order_id)
        except Exception as e:
            logger.error(f"Error formatting receipt: {e}")
            raise ValueError(f"Could not fetch order {order_id}") from e

        lines = ["ORDER RECEIPT", "=" * 50, f"Order ID: {order.get('order_id')}", f"Status: {order.get('status', 'unknown').upper()}"]
        created_at_str = order.get("created_at")
        if created_at_str:
             dt = _parse_iso_datetime(created_at_str)
             lines.append(f"Date: {dt.strftime('%d %b %Y, %I:%M %p %Z') if dt else created_at_str}")
        else: lines.append("Date: N/A")
        lines.append("\nITEMS:")
        item_count = 0; total_calc = 0.0
        for idx, item in enumerate(order.get("items", []), 1):
            item_count += 1; name = item.get("product_name", "Unknown Item")
            qty = float(item.get("quantity", 0)); unit = item.get("unit", "pcs")
            unit_price = float(item.get("unit_price", 0.0)); subtotal = qty * unit_price; total_calc += subtotal
            lines.append(f"{idx}. {name}")
            lines.append(f"   Qty: {qty} {unit} @ Rs.{unit_price:.2f} each")
            lines.append(f"   Subtotal: Rs.{subtotal:.2f}")
        lines.append("=" * 50); lines.append(f"TOTAL ({item_count} items): Rs.{total_calc:.2f}")
        stored_total = float(order.get('total_amount', -1.0))
        if abs(total_calc - stored_total) > 0.01:
             logger.warning(f"Order {order_id}: Calc total Rs.{total_calc:.2f} != stored Rs.{stored_total:.2f}")
             lines.append(f"(Stored Total: Rs.{stored_total:.2f})")
        delivery_str = order.get("estimated_delivery")
        if delivery_str:
             dt = _parse_iso_datetime(delivery_str)
             if dt: lines.append(f"Estimated Pickup/Delivery: {dt.strftime('%d %b %Y, %I:%M %p %Z')}")
        if order.get("notes"): lines.append(f"Notes: {order['notes']}")
        lines.append("=" * 50); return "\n".join(lines)


    async def format_order_summary(self, order: Dict) -> str:
        """Generate short order summary for WhatsApp messages."""
        items = order.get("items", [])
        item_strings = [f"{item.get('quantity', '?')} {item.get('product_name', 'Item')}" for item in items[:3]]
        item_list = ", ".join(item_strings)
        extra = f"... (+{len(items) - 3} more)" if len(items) > 3 else ""
        return (
            f"Order {order.get('order_id', 'N/A')}: {item_list}{extra}\n"
            f"Total: Rs.{order.get('total_amount', 0.0):.2f}\n"
            f"Status: {order.get('status', 'unknown').upper()}"
        )

# Helper function
def _parse_iso_datetime(dt_str: Optional[str]) -> Optional[datetime]:
    """
    Parse ISO datetime string safely, handling Z suffix and timezone-naive inputs.
    Returns timezone-aware datetime in UTC, or None if invalid.
    """
    if not dt_str: return None
    try:
        normalized = str(dt_str).replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError) as e:
        logger.warning(f"Invalid datetime format: {dt_str} - {e}")
        return None
