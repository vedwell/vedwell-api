"""
Live Tracking and Analytics Module for Vedwell Sales Order System
This is an ADD-ON module that does not modify existing features.
"""

from fastapi import APIRouter, HTTPException, Depends, status
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime, timedelta, timezone, time
from bson import ObjectId
import math
from haversine import haversine, Unit

# Create tracking router - all routes prefixed with /api/tracking
tracking_router = APIRouter(prefix="/api/tracking", tags=["tracking"])

# ==================== TRACKING MODELS ====================

class LocationUpdate(BaseModel):
    latitude: float
    longitude: float
    accuracy: Optional[float] = None
    battery_level: Optional[int] = None
    timestamp: Optional[str] = None

class DutyStatusUpdate(BaseModel):
    is_on_duty: bool

class ConsentUpdate(BaseModel):
    consent_given: bool

class WorkHoursUpdate(BaseModel):
    start_hour: int = 9
    start_minute: int = 30
    end_hour: int = 19
    end_minute: int = 30
    timezone: str = "Asia/Kolkata"

class TrackingSettingsUpdate(BaseModel):
    work_hours: Optional[WorkHoursUpdate] = None
    tracking_interval_seconds: int = 60
    data_retention_days: int = 30
    stop_threshold_minutes: int = 5
    idle_alert_minutes: int = 60
    low_battery_threshold: int = 15

class UserTrackingToggle(BaseModel):
    tracking_enabled: bool

class DateRangeRequest(BaseModel):
    start_date: str
    end_date: str
    user_id: Optional[str] = None

# ==================== HELPER FUNCTIONS ====================

def calculate_distance(locations: list) -> float:
    """Calculate total distance traveled in km from a list of location points."""
    if len(locations) < 2:
        return 0.0
    
    total_distance = 0.0
    for i in range(1, len(locations)):
        prev = (locations[i-1]['latitude'], locations[i-1]['longitude'])
        curr = (locations[i]['latitude'], locations[i]['longitude'])
        total_distance += haversine(prev, curr, unit=Unit.KILOMETERS)
    
    return round(total_distance, 2)

def identify_stops(locations: list, threshold_minutes: int = 5) -> list:
    """Identify stop points where user stayed for more than threshold_minutes."""
    if len(locations) < 2:
        return []
    
    stops = []
    current_stop_start = None
    current_stop_location = None
    
    for i in range(1, len(locations)):
        prev = locations[i-1]
        curr = locations[i]
        
        prev_coords = (prev['latitude'], prev['longitude'])
        curr_coords = (curr['latitude'], curr['longitude'])
        distance = haversine(prev_coords, curr_coords, unit=Unit.METERS)
        
        # If movement is less than 50 meters, consider it as same location
        if distance < 50:
            if current_stop_start is None:
                current_stop_start = prev['timestamp']
                current_stop_location = prev
        else:
            if current_stop_start is not None:
                stop_duration = (curr['timestamp'] - current_stop_start).total_seconds() / 60
                if stop_duration >= threshold_minutes:
                    stops.append({
                        'latitude': current_stop_location['latitude'],
                        'longitude': current_stop_location['longitude'],
                        'start_time': current_stop_start.isoformat(),
                        'end_time': prev['timestamp'].isoformat(),
                        'duration_minutes': round(stop_duration, 1)
                    })
                current_stop_start = None
                current_stop_location = None
    
    return stops

def is_within_work_hours(work_hours: dict) -> bool:
    """Check if current time is within configured work hours."""
    now = datetime.now(timezone.utc)
    
    # Convert to local time based on timezone (simplified - using UTC offset for IST)
    # In production, use pytz or zoneinfo for proper timezone handling
    local_now = now + timedelta(hours=5, minutes=30)  # IST offset
    
    current_time = local_now.time()
    start_time = time(work_hours.get('start_hour', 9), work_hours.get('start_minute', 30))
    end_time = time(work_hours.get('end_hour', 19), work_hours.get('end_minute', 30))
    
    return start_time <= current_time <= end_time

# ==================== TRACKING ENDPOINTS ====================

def create_tracking_routes(db, get_current_user, require_admin, sio):
    """Create tracking routes with access to database and auth functions."""
    
    # ==================== SALES TEAM ENDPOINTS ====================
    
    @tracking_router.get("/consent")
    async def get_consent_status(current_user: dict = Depends(get_current_user)):
        """Check if user has given tracking consent."""
        consent = await db.tracking_consent.find_one({"user_id": str(current_user["_id"])})
        return {
            "consent_given": consent.get("consent_given", False) if consent else False,
            "consent_date": consent.get("consent_date") if consent else None
        }
    
    @tracking_router.post("/consent")
    async def update_consent(
        consent_data: ConsentUpdate,
        current_user: dict = Depends(get_current_user)
    ):
        """Update user's tracking consent."""
        user_id = str(current_user["_id"])
        
        await db.tracking_consent.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "user_id": user_id,
                    "consent_given": consent_data.consent_given,
                    "consent_date": datetime.now(timezone.utc).isoformat(),
                    "user_name": current_user.get("name", "")
                }
            },
            upsert=True
        )
        
        return {"message": "Consent updated successfully", "consent_given": consent_data.consent_given}
    
    @tracking_router.get("/duty-status")
    async def get_duty_status(current_user: dict = Depends(get_current_user)):
        """Get current duty status for logged in user."""
        user_id = str(current_user["_id"])
        
        status = await db.duty_status.find_one({"user_id": user_id})
        settings = await db.tracking_settings.find_one({"type": "global"})
        
        work_hours = settings.get("work_hours", {}) if settings else {}
        within_work_hours = is_within_work_hours(work_hours)
        
        # Get user's tracking enabled status
        user_tracking = await db.user_tracking_settings.find_one({"user_id": user_id})
        tracking_enabled = user_tracking.get("tracking_enabled", True) if user_tracking else True
        
        return {
            "is_on_duty": status.get("is_on_duty", False) if status else False,
            "last_updated": status.get("last_updated") if status else None,
            "within_work_hours": within_work_hours,
            "tracking_enabled": tracking_enabled,
            "work_hours": work_hours
        }
    
    @tracking_router.post("/duty-status")
    async def update_duty_status(
        status_data: DutyStatusUpdate,
        current_user: dict = Depends(get_current_user)
    ):
        """Update duty status (On Duty / Off Duty)."""
        user_id = str(current_user["_id"])
        
        # Check if user has given consent
        consent = await db.tracking_consent.find_one({"user_id": user_id})
        if not consent or not consent.get("consent_given", False):
            raise HTTPException(
                status_code=400,
                detail="Please accept location tracking consent before going on duty"
            )
        
        # Check if admin has enabled tracking for this user
        user_tracking = await db.user_tracking_settings.find_one({"user_id": user_id})
        if user_tracking and not user_tracking.get("tracking_enabled", True):
            raise HTTPException(
                status_code=400,
                detail="Location tracking has been disabled for your account by admin"
            )
        
        # Get work hours settings
        settings = await db.tracking_settings.find_one({"type": "global"})
        work_hours = settings.get("work_hours", {}) if settings else {}
        within_work_hours = is_within_work_hours(work_hours)
        
        now = datetime.now(timezone.utc)
        
        # Update duty status
        await db.duty_status.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "user_id": user_id,
                    "is_on_duty": status_data.is_on_duty,
                    "last_updated": now.isoformat(),
                    "user_name": current_user.get("name", ""),
                    "within_work_hours": within_work_hours
                }
            },
            upsert=True
        )
        
        # Log duty change for analytics
        await db.duty_logs.insert_one({
            "user_id": user_id,
            "user_name": current_user.get("name", ""),
            "action": "on_duty" if status_data.is_on_duty else "off_duty",
            "timestamp": now.isoformat(),
            "within_work_hours": within_work_hours
        })
        
        # Emit socket event to admin
        await sio.emit('duty_status_changed', {
            "user_id": user_id,
            "user_name": current_user.get("name", ""),
            "is_on_duty": status_data.is_on_duty,
            "timestamp": now.isoformat()
        })
        
        message = "You are now On Duty" if status_data.is_on_duty else "You are now Off Duty"
        if status_data.is_on_duty and not within_work_hours:
            message += " (Note: Outside work hours - tracking paused)"
        
        return {
            "message": message,
            "is_on_duty": status_data.is_on_duty,
            "within_work_hours": within_work_hours
        }
    
    @tracking_router.post("/location")
    async def update_location(
        location: LocationUpdate,
        current_user: dict = Depends(get_current_user)
    ):
        """Submit location update (only works when on duty and within work hours)."""
        user_id = str(current_user["_id"])
        
        # Check duty status
        status = await db.duty_status.find_one({"user_id": user_id})
        if not status or not status.get("is_on_duty", False):
            return {"message": "Not on duty - location not recorded", "recorded": False}
        
        # Check work hours
        settings = await db.tracking_settings.find_one({"type": "global"})
        work_hours = settings.get("work_hours", {}) if settings else {}
        if not is_within_work_hours(work_hours):
            return {"message": "Outside work hours - location not recorded", "recorded": False}
        
        # Check if tracking is enabled for user
        user_tracking = await db.user_tracking_settings.find_one({"user_id": user_id})
        if user_tracking and not user_tracking.get("tracking_enabled", True):
            return {"message": "Tracking disabled by admin - location not recorded", "recorded": False}
        
        # Check battery level
        low_battery_threshold = settings.get("low_battery_threshold", 15) if settings else 15
        if location.battery_level and location.battery_level < low_battery_threshold:
            return {"message": "Low battery - location not recorded to save power", "recorded": False}
        
        now = datetime.now(timezone.utc)
        
        # Store location
        location_doc = {
            "user_id": user_id,
            "user_name": current_user.get("name", ""),
            "latitude": location.latitude,
            "longitude": location.longitude,
            "accuracy": location.accuracy,
            "battery_level": location.battery_level,
            "timestamp": now,
            "date": now.strftime("%Y-%m-%d")
        }
        
        await db.location_logs.insert_one(location_doc)
        
        # Update last known location for live tracking
        await db.live_locations.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "user_id": user_id,
                    "user_name": current_user.get("name", ""),
                    "latitude": location.latitude,
                    "longitude": location.longitude,
                    "accuracy": location.accuracy,
                    "battery_level": location.battery_level,
                    "last_updated": now.isoformat(),
                    "is_on_duty": True
                }
            },
            upsert=True
        )
        
        # Emit real-time location update to admin
        await sio.emit('location_update', {
            "user_id": user_id,
            "user_name": current_user.get("name", ""),
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timestamp": now.isoformat()
        })
        
        return {"message": "Location recorded", "recorded": True, "timestamp": now.isoformat()}
    
    @tracking_router.get("/my-location")
    async def get_my_last_location(current_user: dict = Depends(get_current_user)):
        """Get user's last recorded location."""
        user_id = str(current_user["_id"])
        
        location = await db.live_locations.find_one({"user_id": user_id})
        if not location:
            return {"has_location": False}
        
        return {
            "has_location": True,
            "latitude": location.get("latitude"),
            "longitude": location.get("longitude"),
            "last_updated": location.get("last_updated"),
            "accuracy": location.get("accuracy")
        }
    
    # ==================== ADMIN ENDPOINTS ====================
    
    @tracking_router.get("/settings")
    async def get_tracking_settings(admin: dict = Depends(require_admin)):
        """Get global tracking settings (Admin only)."""
        settings = await db.tracking_settings.find_one({"type": "global"})
        
        if not settings:
            # Return defaults
            return {
                "work_hours": {
                    "start_hour": 9,
                    "start_minute": 30,
                    "end_hour": 19,
                    "end_minute": 30,
                    "timezone": "Asia/Kolkata"
                },
                "tracking_interval_seconds": 60,
                "data_retention_days": 30,
                "stop_threshold_minutes": 5,
                "idle_alert_minutes": 60,
                "low_battery_threshold": 15
            }
        
        return {
            "work_hours": settings.get("work_hours", {}),
            "tracking_interval_seconds": settings.get("tracking_interval_seconds", 60),
            "data_retention_days": settings.get("data_retention_days", 30),
            "stop_threshold_minutes": settings.get("stop_threshold_minutes", 5),
            "idle_alert_minutes": settings.get("idle_alert_minutes", 60),
            "low_battery_threshold": settings.get("low_battery_threshold", 15)
        }
    
    @tracking_router.put("/settings")
    async def update_tracking_settings(
        settings: TrackingSettingsUpdate,
        admin: dict = Depends(require_admin)
    ):
        """Update global tracking settings (Admin only)."""
        update_data = {"type": "global", "updated_at": datetime.now(timezone.utc).isoformat()}
        
        if settings.work_hours:
            update_data["work_hours"] = settings.work_hours.dict()
        
        update_data["tracking_interval_seconds"] = settings.tracking_interval_seconds
        update_data["data_retention_days"] = settings.data_retention_days
        update_data["stop_threshold_minutes"] = settings.stop_threshold_minutes
        update_data["idle_alert_minutes"] = settings.idle_alert_minutes
        update_data["low_battery_threshold"] = settings.low_battery_threshold
        
        await db.tracking_settings.update_one(
            {"type": "global"},
            {"$set": update_data},
            upsert=True
        )
        
        return {"message": "Settings updated successfully"}
    
    @tracking_router.get("/live")
    async def get_live_locations(admin: dict = Depends(require_admin)):
        """Get all sales persons with their live locations (Admin only)."""
        # Get all sales users
        users = await db.users.find({"role": "sales", "active": {"$ne": False}}).to_list(100)
        
        result = []
        for user in users:
            user_id = str(user["_id"])
            
            # Get duty status
            duty = await db.duty_status.find_one({"user_id": user_id})
            is_on_duty = duty.get("is_on_duty", False) if duty else False
            
            # Get live location
            location = await db.live_locations.find_one({"user_id": user_id})
            
            # Get user tracking settings
            user_tracking = await db.user_tracking_settings.find_one({"user_id": user_id})
            tracking_enabled = user_tracking.get("tracking_enabled", True) if user_tracking else True
            
            result.append({
                "id": user_id,
                "name": user.get("name", ""),
                "email": user.get("email", ""),
                "is_on_duty": is_on_duty,
                "tracking_enabled": tracking_enabled,
                "has_location": location is not None,
                "latitude": location.get("latitude") if location else None,
                "longitude": location.get("longitude") if location else None,
                "last_updated": location.get("last_updated") if location else None,
                "battery_level": location.get("battery_level") if location else None
            })
        
        return {"sales_persons": result}
    
    @tracking_router.put("/user/{user_id}/tracking")
    async def toggle_user_tracking(
        user_id: str,
        toggle: UserTrackingToggle,
        admin: dict = Depends(require_admin)
    ):
        """Enable/disable tracking for a specific user (Admin only)."""
        # Verify user exists
        user = await db.users.find_one({"_id": ObjectId(user_id)})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        await db.user_tracking_settings.update_one(
            {"user_id": user_id},
            {
                "$set": {
                    "user_id": user_id,
                    "tracking_enabled": toggle.tracking_enabled,
                    "updated_by": str(admin["_id"]),
                    "updated_at": datetime.now(timezone.utc).isoformat()
                }
            },
            upsert=True
        )
        
        return {
            "message": f"Tracking {'enabled' if toggle.tracking_enabled else 'disabled'} for {user.get('name', 'user')}",
            "tracking_enabled": toggle.tracking_enabled
        }
    
    @tracking_router.get("/analytics/{user_id}")
    async def get_user_analytics(
        user_id: str,
        date: Optional[str] = None,
        admin: dict = Depends(require_admin)
    ):
        """Get tracking analytics for a specific user (Admin only)."""
        target_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        
        # Get user info
        user = await db.users.find_one({"_id": ObjectId(user_id)})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Get location logs for the date
        locations = await db.location_logs.find({
            "user_id": user_id,
            "date": target_date
        }).sort("timestamp", 1).to_list(10000)
        
        # Get duty logs for the date
        duty_logs = await db.duty_logs.find({
            "user_id": user_id,
            "timestamp": {"$regex": f"^{target_date}"}
        }).sort("timestamp", 1).to_list(100)
        
        # Calculate total on-duty time
        total_on_duty_minutes = 0
        on_duty_start = None
        for log in duty_logs:
            if log["action"] == "on_duty":
                on_duty_start = datetime.fromisoformat(log["timestamp"].replace("Z", "+00:00"))
            elif log["action"] == "off_duty" and on_duty_start:
                off_time = datetime.fromisoformat(log["timestamp"].replace("Z", "+00:00"))
                total_on_duty_minutes += (off_time - on_duty_start).total_seconds() / 60
                on_duty_start = None
        
        # If still on duty, calculate up to now
        if on_duty_start:
            total_on_duty_minutes += (datetime.now(timezone.utc) - on_duty_start).total_seconds() / 60
        
        # Calculate distance
        total_distance = calculate_distance(locations)
        
        # Get settings for stop threshold
        settings = await db.tracking_settings.find_one({"type": "global"})
        stop_threshold = settings.get("stop_threshold_minutes", 5) if settings else 5
        
        # Identify stops
        stops = identify_stops(locations, stop_threshold)
        
        # Get first and last timestamps
        first_checkin = locations[0]["timestamp"].isoformat() if locations else None
        last_checkout = locations[-1]["timestamp"].isoformat() if locations else None
        
        # Get orders for the date
        orders = await db.orders.find({
            "sales_person_id": user_id,
            "created_at": {"$regex": f"^{target_date}"}
        }).to_list(1000)
        
        return {
            "user_id": user_id,
            "user_name": user.get("name", ""),
            "date": target_date,
            "total_on_duty_minutes": round(total_on_duty_minutes, 1),
            "total_on_duty_hours": round(total_on_duty_minutes / 60, 2),
            "total_distance_km": total_distance,
            "total_stops": len(stops),
            "stops": stops,
            "first_checkin": first_checkin,
            "last_checkout": last_checkout,
            "total_locations_logged": len(locations),
            "orders_count": len(orders),
            "visits_to_orders_ratio": round(len(orders) / max(len(stops), 1), 2)
        }
    
    @tracking_router.get("/route/{user_id}/{date}")
    async def get_route_history(
        user_id: str,
        date: str,
        admin: dict = Depends(require_admin)
    ):
        """Get route history for a specific user and date (Admin only)."""
        # Get user info
        user = await db.users.find_one({"_id": ObjectId(user_id)})
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        
        # Get location logs
        locations = await db.location_logs.find({
            "user_id": user_id,
            "date": date
        }).sort("timestamp", 1).to_list(10000)
        
        # Format for map display
        route_points = []
        for loc in locations:
            route_points.append({
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "timestamp": loc["timestamp"].isoformat(),
                "accuracy": loc.get("accuracy"),
                "battery_level": loc.get("battery_level")
            })
        
        # Get settings for stop threshold
        settings = await db.tracking_settings.find_one({"type": "global"})
        stop_threshold = settings.get("stop_threshold_minutes", 5) if settings else 5
        
        # Identify stops
        stops = identify_stops(locations, stop_threshold)
        
        return {
            "user_id": user_id,
            "user_name": user.get("name", ""),
            "date": date,
            "route_points": route_points,
            "stops": stops,
            "total_points": len(route_points),
            "total_distance_km": calculate_distance(locations)
        }
    
    @tracking_router.get("/alerts")
    async def get_tracking_alerts(admin: dict = Depends(require_admin)):
        """Get active tracking alerts (Admin only)."""
        settings = await db.tracking_settings.find_one({"type": "global"})
        idle_threshold = settings.get("idle_alert_minutes", 60) if settings else 60
        work_hours = settings.get("work_hours", {}) if settings else {}
        
        alerts = []
        now = datetime.now(timezone.utc)
        within_work_hours = is_within_work_hours(work_hours)
        
        # Get all on-duty sales persons
        duty_statuses = await db.duty_status.find({"is_on_duty": True}).to_list(100)
        
        for status in duty_statuses:
            user_id = status["user_id"]
            
            # Check for idle alert
            last_location = await db.location_logs.find_one(
                {"user_id": user_id},
                sort=[("timestamp", -1)]
            )
            
            if last_location:
                last_time = last_location["timestamp"]
                if isinstance(last_time, str):
                    last_time = datetime.fromisoformat(last_time.replace("Z", "+00:00"))
                
                # Ensure both datetimes are timezone-aware
                if last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)
                
                idle_minutes = (now - last_time).total_seconds() / 60
                
                if idle_minutes > idle_threshold:
                    alerts.append({
                        "type": "idle",
                        "severity": "warning",
                        "user_id": user_id,
                        "user_name": status.get("user_name", ""),
                        "message": f"No movement for {round(idle_minutes)} minutes while On Duty",
                        "idle_minutes": round(idle_minutes),
                        "timestamp": now.isoformat()
                    })
            else:
                # On duty but no location recorded
                alerts.append({
                    "type": "no_location",
                    "severity": "info",
                    "user_id": user_id,
                    "user_name": status.get("user_name", ""),
                    "message": "On Duty but no location recorded yet",
                    "timestamp": now.isoformat()
                })
        
        # Check for off-duty during work hours
        if within_work_hours:
            # Get all sales users
            users = await db.users.find({"role": "sales", "active": {"$ne": False}}).to_list(100)
            
            for user in users:
                user_id = str(user["_id"])
                duty = await db.duty_status.find_one({"user_id": user_id})
                
                if not duty or not duty.get("is_on_duty", False):
                    # Check if they went off duty today during work hours
                    today = now.strftime("%Y-%m-%d")
                    off_duty_log = await db.duty_logs.find_one({
                        "user_id": user_id,
                        "action": "off_duty",
                        "within_work_hours": True,
                        "timestamp": {"$regex": f"^{today}"}
                    }, sort=[("timestamp", -1)])
                    
                    if off_duty_log:
                        alerts.append({
                            "type": "early_off_duty",
                            "severity": "info",
                            "user_id": user_id,
                            "user_name": user.get("name", ""),
                            "message": "Went Off Duty during work hours",
                            "timestamp": off_duty_log["timestamp"]
                        })
        
        return {"alerts": alerts, "within_work_hours": within_work_hours}
    
    @tracking_router.get("/summary")
    async def get_tracking_summary(
        date: Optional[str] = None,
        admin: dict = Depends(require_admin)
    ):
        """Get summary dashboard data (Admin only)."""
        target_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        
        # Get all sales users
        users = await db.users.find({"role": "sales", "active": {"$ne": False}}).to_list(100)
        
        summary = []
        for user in users:
            user_id = str(user["_id"])
            
            # Get locations for the day
            locations = await db.location_logs.find({
                "user_id": user_id,
                "date": target_date
            }).to_list(10000)
            
            # Get orders for the day
            orders = await db.orders.find({
                "sales_person_id": user_id,
                "created_at": {"$regex": f"^{target_date}"}
            }).to_list(1000)
            
            # Calculate metrics
            distance = calculate_distance(locations)
            
            settings = await db.tracking_settings.find_one({"type": "global"})
            stop_threshold = settings.get("stop_threshold_minutes", 5) if settings else 5
            stops = identify_stops(locations, stop_threshold)
            
            summary.append({
                "user_id": user_id,
                "user_name": user.get("name", ""),
                "total_distance_km": distance,
                "total_stops": len(stops),
                "orders_count": len(orders),
                "locations_count": len(locations)
            })
        
        # Sort by distance (top performers)
        summary.sort(key=lambda x: x["total_distance_km"], reverse=True)
        
        return {
            "date": target_date,
            "summary": summary,
            "total_sales_persons": len(users),
            "total_orders": sum(s["orders_count"] for s in summary),
            "total_distance_km": round(sum(s["total_distance_km"] for s in summary), 2)
        }
    
    @tracking_router.get("/export")
    async def export_tracking_report(
        start_date: str,
        end_date: str,
        user_id: Optional[str] = None,
        format: str = "json",
        admin: dict = Depends(require_admin)
    ):
        """Export tracking report (Admin only)."""
        # Build query
        query = {"date": {"$gte": start_date, "$lte": end_date}}
        if user_id:
            query["user_id"] = user_id
        
        # Get all locations in range
        locations = await db.location_logs.find(query).sort("timestamp", 1).to_list(100000)
        
        # Group by user and date
        report_data = {}
        for loc in locations:
            key = f"{loc['user_id']}_{loc['date']}"
            if key not in report_data:
                report_data[key] = {
                    "user_id": loc["user_id"],
                    "user_name": loc.get("user_name", ""),
                    "date": loc["date"],
                    "locations": []
                }
            report_data[key]["locations"].append(loc)
        
        # Calculate metrics for each day
        report = []
        for key, data in report_data.items():
            distance = calculate_distance(data["locations"])
            
            settings = await db.tracking_settings.find_one({"type": "global"})
            stop_threshold = settings.get("stop_threshold_minutes", 5) if settings else 5
            stops = identify_stops(data["locations"], stop_threshold)
            
            # Get orders
            orders = await db.orders.find({
                "sales_person_id": data["user_id"],
                "created_at": {"$regex": f"^{data['date']}"}
            }).to_list(1000)
            
            report.append({
                "user_id": data["user_id"],
                "user_name": data["user_name"],
                "date": data["date"],
                "total_distance_km": distance,
                "total_stops": len(stops),
                "orders_count": len(orders),
                "first_location": data["locations"][0]["timestamp"].isoformat() if data["locations"] else None,
                "last_location": data["locations"][-1]["timestamp"].isoformat() if data["locations"] else None
            })
        
        report.sort(key=lambda x: (x["date"], x["user_name"]))
        
        return {
            "start_date": start_date,
            "end_date": end_date,
            "report": report,
            "total_records": len(report)
        }
    
    return tracking_router
