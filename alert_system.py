# alert_system.py - Alert & Notification System
"""
Generates and sends alerts based on business rules
UPDATED: Implemented delivery channels, deduplication, and validation
VERSION: 1.1.0
"""

import os
import logging
import asyncio
from typing import Dict, Any, List, Optional, Union
from datetime import datetime, timezone, timedelta
from enum import Enum

from pymongo import ReturnDocument
from bson import ObjectId
from bson.errors import InvalidId

from db import get_db

logger = logging.getLogger(__name__)

# Configuration
ALERT_DEDUP_WINDOW_MINUTES = int(os.getenv("ALERT_DEDUP_WINDOW_MINUTES", "5"))
MAX_ALERTS_FETCH = int(os.getenv("MAX_ALERTS_FETCH", "100"))


# ============================================================
# ENUMS
# ============================================================

class AlertPriority(Enum):
    """Alert priority levels."""
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class AlertChannel(Enum):
    """Alert delivery channels."""
    WHATSAPP = "whatsapp"
    EMAIL = "email"
    SMS = "sms"
    DASHBOARD = "dashboard"


# ============================================================
# ALERT TEMPLATES
# ============================================================

ALERT_TEMPLATES = {
    "low_stock_alert": {
        "title": "⚠️ Low Stock Alert: {product_name}",
        "message": (
            "Stock for *{product_name}* is low!\n\n"
            "Current: {quantity} {unit}\n"
            "Reorder level: {reorder_level} {unit}\n\n"
            "Please restock soon."
        )
    },
    "restock_reminder": {
        "title": "🔔 Restock Reminder: {product_name}",
        "message": (
            "Time to restock *{product_name}*\n\n"
            "Current stock: {quantity} {unit}\n"
            "Preferred suppliers: {suppliers}"
        )
    },
    "sales_target": {
        "title": "🎯 Sales Target Update",
        "message": (
            "Sales today: ₹{sales_amount}\n"
            "Target: ₹{target_amount}\n"
            "Progress: {progress}%"
        )
    },
    "monthly_report": {
        "title": "📊 Monthly Report Ready",
        "message": (
            "Your monthly report for {month} is ready!\n\n"
            "Total sales: ₹{total_sales}\n"
            "View full report on dashboard."
        )
    }
}


# ============================================================
# ALERT SYSTEM
# ============================================================

class AlertSystem:
    """
    Manages alerts and notifications for merchants.
    """
    
    def _validate_object_id(self, alert_id: str) -> ObjectId:
        """Validate and convert string to ObjectId."""
        try:
            return ObjectId(alert_id)
        except (InvalidId, TypeError) as e:
            raise ValueError(f"Invalid alert_id format: {alert_id}") from e
    
    
    def _normalize_channels(
        self,
        channels: Optional[Union[List[str], List[AlertChannel]]],
        priority: AlertPriority
    ) -> List[AlertChannel]:
        """
        Validate and normalize channels, applying defaults based on priority.
        
        Args:
            channels: List of channels (strings or enums)
            priority: Alert priority
        
        Returns:
            List of validated AlertChannel enums
        """
        if channels is None:
            # Default channels based on priority
            if priority == AlertPriority.CRITICAL:
                return [AlertChannel.WHATSAPP, AlertChannel.EMAIL, AlertChannel.DASHBOARD]
            elif priority == AlertPriority.HIGH:
                return [AlertChannel.WHATSAPP, AlertChannel.DASHBOARD]
            elif priority == AlertPriority.MEDIUM:
                return [AlertChannel.DASHBOARD, AlertChannel.EMAIL]
            else:
                return [AlertChannel.DASHBOARD]
        
        # Normalize to enums
        normalized = []
        for ch in channels:
            if isinstance(ch, AlertChannel):
                normalized.append(ch)
            elif isinstance(ch, str):
                try:
                    normalized.append(AlertChannel(ch))
                except ValueError:
                    logger.warning(f"Unknown channel: {ch}. Skipping.")
            else:
                logger.warning(f"Invalid channel type: {type(ch)}")
        
        if not normalized:
            raise ValueError("No valid channels specified for alert")
        
        return normalized
    
    
    async def _check_duplicate(
        self,
        merchant_id: str,
        alert_type: str
    ) -> Optional[Dict[str, Any]]:
        """
        Check for duplicate alerts within time window.
        
        Args:
            merchant_id: Merchant identifier
            alert_type: Alert type
        
        Returns:
            Existing alert if found, None otherwise
        """
        db = await get_db()
        collection = await db.get_collection("alerts")
        
        cutoff_time = datetime.now(timezone.utc) - timedelta(minutes=ALERT_DEDUP_WINDOW_MINUTES)
        
        existing = await collection.find_one({
            "merchant_id": merchant_id,
            "alert_type": alert_type,
            "created_at": {"$gte": cutoff_time}
        })
        
        return existing
    
    
    async def create_alert(
        self,
        merchant_id: str,
        alert_type: str,
        title: str,
        message: str,
        priority: AlertPriority = AlertPriority.MEDIUM,
        channels: Optional[Union[List[str], List[AlertChannel]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        check_duplicates: bool = True
    ) -> Dict[str, Any]:
        """
        Create an alert for merchant with deduplication.
        
        Args:
            merchant_id: Merchant identifier
            alert_type: Type of alert (low_stock, sales_target, etc.)
            title: Alert title
            message: Alert message
            priority: Alert priority
            channels: Delivery channels
            metadata: Additional metadata
            check_duplicates: If True, check for recent duplicates
        
        Returns:
            Created alert document
        """
        # Validate merchant exists
        db = await get_db()
        merchants_collection = await db.get_collection("merchants")
        merchant = await merchants_collection.find_one({"merchant_id": merchant_id})
        
        if not merchant:
            logger.warning(f"Merchant {merchant_id} not found, creating alert anyway")
        
        # Check for duplicates
        if check_duplicates:
            existing = await self._check_duplicate(merchant_id, alert_type)
            if existing:
                logger.info(
                    f"Similar alert already exists for {merchant_id} (type: {alert_type}), "
                    f"skipping duplicate"
                )
                existing["_id"] = str(existing["_id"])
                return existing
        
        # Normalize channels
        normalized_channels = self._normalize_channels(channels, priority)
        
        db = await get_db()
        collection = await db.get_collection("alerts")
        
        # Create alert document
        alert_doc = {
            "merchant_id": merchant_id,
            "alert_type": alert_type,
            "title": title,
            "message": message,
            "priority": priority.value,
            "channels": [ch.value for ch in normalized_channels],
            "created_at": datetime.now(timezone.utc),
            "read": False,
            "read_at": None,
            "metadata": metadata or {},
            "delivery_status": {}
        }
        
        result = await collection.insert_one(alert_doc)
        alert_doc["_id"] = str(result.inserted_id)
        
        logger.info(f"✅ Created {priority.value} alert for {merchant_id}: {title}")
        
        # Send through configured channels
        delivery_status = await self._send_alert(merchant_id, alert_doc, normalized_channels)
        alert_doc["delivery_status"] = delivery_status
        
        # Update delivery status in database
        await collection.update_one(
            {"_id": result.inserted_id},
            {"$set": {"delivery_status": delivery_status}}
        )
        
        return alert_doc
    
    
    async def create_alert_from_template(
        self,
        merchant_id: str,
        alert_type: str,
        template_vars: Dict[str, Any],
        priority: AlertPriority = AlertPriority.MEDIUM,
        channels: Optional[List[AlertChannel]] = None
    ) -> Dict[str, Any]:
        """
        Create alert using predefined template.
        
        Args:
            merchant_id: Merchant identifier
            alert_type: Alert type (must match template key)
            template_vars: Variables to substitute in template
            priority: Alert priority
            channels: Delivery channels
        
        Returns:
            Created alert document
        """
        template = ALERT_TEMPLATES.get(alert_type)
        if not template:
            raise ValueError(f"No template found for alert_type: {alert_type}")
        
        try:
            title = template["title"].format(**template_vars)
            message = template["message"].format(**template_vars)
        except KeyError as e:
            raise ValueError(f"Missing template variable: {e}")
        
        return await self.create_alert(
            merchant_id=merchant_id,
            alert_type=alert_type,
            title=title,
            message=message,
            priority=priority,
            channels=channels,
            metadata=template_vars
        )
    
    
    async def _send_alert(
        self,
        merchant_id: str,
        alert_doc: Dict[str, Any],
        channels: List[AlertChannel]
    ) -> Dict[str, Any]:
        """
        Send alert through configured channels and return status.
        
        Args:
            merchant_id: Merchant identifier
            alert_doc: Alert document
            channels: List of channels to send through
        
        Returns:
            Dictionary with delivery status per channel
        """
        status = {
            "sent": True,
            "channels": {}
        }
        
        for channel in channels:
            try:
                if channel == AlertChannel.WHATSAPP:
                    success = await self._send_whatsapp_alert(merchant_id, alert_doc)
                    status["channels"][channel.value] = "sent" if success else "failed"
                    if not success:
                        status["sent"] = False
                
                elif channel == AlertChannel.EMAIL:
                    success = await self._send_email_alert(merchant_id, alert_doc)
                    status["channels"][channel.value] = "sent" if success else "failed"
                    if not success:
                        status["sent"] = False
                
                elif channel == AlertChannel.SMS:
                    success = await self._send_sms_alert(merchant_id, alert_doc)
                    status["channels"][channel.value] = "sent" if success else "failed"
                    if not success:
                        status["sent"] = False
                
                elif channel == AlertChannel.DASHBOARD:
                    status["channels"][channel.value] = "stored"
                    logger.info(f"📊 Dashboard alert for {merchant_id}")
            
            except Exception as e:
                logger.error(f"Failed to send {channel.value} alert: {e}", exc_info=True)
                status["channels"][channel.value] = f"error: {str(e)}"
                status["sent"] = False
        
        return status
    
    
    async def _send_whatsapp_alert(self, merchant_id: str, alert_doc: Dict[str, Any]) -> bool:
        """Send alert via WhatsApp."""
        try:
            from integrations import send_whatsapp_message
            
            # Get merchant's WhatsApp phone
            db = await get_db()
            merchants_collection = await db.get_collection("merchants")
            merchant = await merchants_collection.find_one({"merchant_id": merchant_id})
            
            if not merchant or not merchant.get("whatsapp_phone"):
                logger.warning(f"No WhatsApp phone configured for {merchant_id}")
                return False
            
            # Format message
            message = f"*{alert_doc.get('title')}*\n\n{alert_doc.get('message')}"
            
            # Send
            success = await send_whatsapp_message(
                phone=merchant["whatsapp_phone"],
                text=message
            )
            
            if success:
                logger.info(f"✅ WhatsApp alert sent to {merchant_id}")
            else:
                logger.warning(f"⚠️ WhatsApp alert delivery failed for {merchant_id}")
            
            return success
        
        except ImportError:
            logger.error("integrations module not available for WhatsApp alerts")
            return False
        except Exception as e:
            logger.error(f"Error sending WhatsApp alert: {e}", exc_info=True)
            return False
    
    
    async def _send_email_alert(self, merchant_id: str, alert_doc: Dict[str, Any]) -> bool:
        """Send alert via Email."""
        try:
            # TODO: Implement email sending
            # Example with SMTP:
            # import smtplib
            # from email.mime.text import MIMEText
            
            logger.info(f"📧 Email alert for {merchant_id} (not implemented yet)")
            return False
        
        except Exception as e:
            logger.error(f"Error sending email alert: {e}", exc_info=True)
            return False
    
    
    async def _send_sms_alert(self, merchant_id: str, alert_doc: Dict[str, Any]) -> bool:
        """Send alert via SMS."""
        try:
            # TODO: Implement SMS sending (Twilio, AWS SNS, etc.)
            logger.info(f"📲 SMS alert for {merchant_id} (not implemented yet)")
            return False
        
        except Exception as e:
            logger.error(f"Error sending SMS alert: {e}", exc_info=True)
            return False
    
    
    async def get_merchant_alerts(
        self,
        merchant_id: str,
        unread_only: bool = False,
        limit: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Get alerts for merchant.
        
        Args:
            merchant_id: Merchant identifier
            unread_only: If True, only return unread alerts
            limit: Maximum number of alerts to return
        
        Returns:
            List of alert documents
        """
        db = await get_db()
        collection = await db.get_collection("alerts")
        
        filter_criteria = {"merchant_id": merchant_id}
        if unread_only:
            filter_criteria["read"] = False
        
        # 🔧 FIX: Proper to_list usage
        cursor = collection.find(filter_criteria).sort("created_at", -1).limit(limit)
        alerts = await cursor.to_list(length=MAX_ALERTS_FETCH)
        
        # Convert ObjectId to string
        for alert in alerts:
            if "_id" in alert:
                alert["_id"] = str(alert["_id"])
        
        return alerts
    
    
    async def mark_alert_as_read(self, merchant_id: str, alert_id: str) -> bool:
        """
        Mark alert as read.
        
        Args:
            merchant_id: Merchant identifier
            alert_id: Alert identifier
        
        Returns:
            True if marked successfully
        """
        collection = await get_collection("alerts")
        
        try:
            alert_oid = self._validate_object_id(alert_id)
            
            result = await collection.update_one(
                {"_id": alert_oid, "merchant_id": merchant_id},
                {"$set": {"read": True, "read_at": datetime.now(timezone.utc)}}
            )
            
            if result.modified_count > 0:
                logger.debug(f"Marked alert {alert_id} as read")
                return True
            else:
                logger.warning(f"Alert {alert_id} not found or already read")
                return False
        
        except ValueError as e:
            logger.error(f"Invalid alert_id: {e}")
            return False
    
    
    async def delete_alert(self, merchant_id: str, alert_id: str) -> bool:
        """
        Delete an alert.
        
        Args:
            merchant_id: Merchant identifier
            alert_id: Alert identifier
        
        Returns:
            True if deleted successfully
        """
        collection = await get_collection("alerts")
        
        try:
            alert_oid = self._validate_object_id(alert_id)
            
            result = await collection.delete_one({
                "_id": alert_oid,
                "merchant_id": merchant_id
            })
            
            if result.deleted_count > 0:
                logger.info(f"✅ Deleted alert {alert_id}")
                return True
            else:
                logger.warning(f"Alert {alert_id} not found for deletion")
                return False
        
        except ValueError as e:
            logger.error(f"Invalid alert_id: {e}")
            return False


# ============================================================
# GLOBAL INSTANCE
# ============================================================

_alert_system_instance: Optional[AlertSystem] = None
_alert_lock = asyncio.Lock()


async def get_alert_system() -> AlertSystem:
    """Get singleton alert system instance."""
    global _alert_system_instance
    
    if _alert_system_instance is None:
        async with _alert_lock:
            if _alert_system_instance is None:
                _alert_system_instance = AlertSystem()
                logger.info("Created AlertSystem instance")
    
    return _alert_system_instance
