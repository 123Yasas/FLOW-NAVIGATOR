"""
FlowNavigator - Main Flask Application Backend
Tech Stack:
- Backend: Flask
- ML: Python (Random Forest via scikit-learn)
- Database: MongoDB (pymongo + mongomock fallback)
- People Counting: VL53L0X ToF Sensors
- Controller: ESP32 (Wi-Fi + REST API)
- Frontend: HTML + CSS + JavaScript
- Maps: Google Maps Platform
- Deployment: Vercel Ready
"""

import os
import datetime
from flask import Flask, jsonify, request, render_template, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Internal modules
from database import db
from ml.predictor import predictor
from crowdflow_engine import crowdflow_engine
from auth_service import auth_service, admin_required, role_required
import uuid

app = Flask(__name__, static_folder='static', template_folder='templates')
CORS(app)

import socket

PORT = int(os.getenv("PORT", 5000))
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "AIzaSyAOVYRIgupAurZup5y1PRh8Ismb1A3lLao")

# Global system state
SYSTEM_STATE = {
    "emergency_mode": False,
    "emergency_message": "🚨 EMERGENCY EVACUATION ACTIVE - FOLLOW GREEN ILLUMINATED PATHWAYS TO PARKING & EXITS",
    "active_venue_id": "sona-college",
    "data_mode": "real",  # 'demo' (synthetic simulation) or 'real' (live ESP32 ToF hardware)
    "gate_status": "GATE_A_OPEN_GATE_B_CLOSED",
    "gate_a": "OPEN",
    "gate_b": "CLOSED",
    "gate_crowd": 0,
    "gate_capacity": 10
}

# ==================== CORE FRONTEND ROUTES ====================

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/kiosk")
def kiosk():
    return render_template("index.html")

# ==================== SECURE ADMIN AUTHENTICATION & RBAC ====================

@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    """
    Secure Admin Authentication with:
    - Scrypt password hash verification
    - Signed JWT Bearer token generation
    - Brute-force rate limiting (5 failed attempts -> 5 min lockout)
    - Security audit logging
    """
    data = request.get_json() or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    client_ip = request.remote_addr or "127.0.0.1"
    
    if not username or not password:
        return jsonify({
            "success": False,
            "message": "Both username and password are required"
        }), 400

    success, user, result = auth_service.authenticate(username, password, client_ip)
    if not success:
        return jsonify({
            "success": False,
            "message": result
        }), 401

    return jsonify({
        "success": True,
        "role": user.get("role"),
        "user": user,
        "token": result,
        "message": f"Authentication successful. Welcome, {user.get('name', username)}!"
    })

@app.route("/api/admin/verify", methods=["GET"])
@admin_required
def admin_verify_session():
    """Validates active JWT bearer session and returns authenticated user profile."""
    from flask import g
    return jsonify({
        "success": True,
        "authenticated": True,
        "user": g.current_user,
        "message": "Session token is active and valid"
    })

@app.route("/api/admin/logout", methods=["POST"])
def admin_logout():
    """Logs security audit event and terminates active session."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        valid, payload = auth_service.decode_token(auth_header[7:])
        if valid:
            auth_service.log_audit_event("LOGOUT", payload.get("username"), request.remote_addr, "Admin logged out")
    return jsonify({
        "success": True,
        "message": "Signed out successfully from Admin Command Center"
    })

@app.route("/api/admin/change-password", methods=["POST"])
@admin_required
def admin_change_password():
    """Allows authenticated user to securely update their own password."""
    from flask import g
    data = request.get_json() or {}
    old_pw = data.get("current_password", "").strip()
    new_pw = data.get("new_password", "").strip()
    username = g.current_user.get("username")

    if not old_pw or not new_pw:
        return jsonify({"success": False, "message": "Current and new passwords are required"}), 400

    success, message = auth_service.change_password(username, old_pw, new_pw)
    if not success:
        return jsonify({"success": False, "message": message}), 400

    return jsonify({"success": True, "message": message})

@app.route("/api/admin/users", methods=["GET"])
@admin_required
def get_admin_users():
    """Returns system users from secure database (passwords omitted)."""
    users = auth_service.get_all_users()
    return jsonify({"users": users, "total": len(users)})

@app.route("/api/admin/users", methods=["POST"])
@role_required("Super Admin")
def add_admin_user():
    """Creates a new user account with cryptographic password hashing (Super Admin only)."""
    data = request.get_json() or {}
    name = data.get("name", "").strip()
    username = data.get("username", "").strip()
    password = data.get("password", "").strip() or "operator123"
    email = data.get("email", "").strip()
    role = data.get("role", "Safety Dispatcher")
    venue_scope = data.get("venue_scope", "All Venues & Grounds")

    success, new_user, message = auth_service.create_user(name, username, password, email, role, venue_scope)
    if not success:
        return jsonify({"success": False, "message": message}), 400

    return jsonify({"success": True, "user": new_user, "message": message})

@app.route("/api/admin/users/<username>", methods=["DELETE"])
@role_required("Super Admin")
def delete_admin_user(username):
    """Deletes user account (Super Admin only, root system account protected)."""
    success, message = auth_service.delete_user(username)
    if not success:
        return jsonify({"success": False, "message": message}), 403 if "Super Admin" in message else 404
    return jsonify({"success": True, "message": message})

@app.route("/api/admin/audit-logs", methods=["GET"])
@admin_required
def get_admin_audit_logs():
    """Retrieves security audit logs of authentication events."""
    logs = auth_service.get_audit_logs(limit=50)
    return jsonify({"success": True, "logs": logs, "total": len(logs)})

# ==================== REST API ENDPOINTS ====================

@app.route("/api/health", methods=["GET"])
def health():
    db_status = db.get_status()
    ml_status = predictor.get_model_info()
    return jsonify({
        "status": "healthy",
        "service": "FlowNavigator Central Dispatcher",
        "timestamp": datetime.datetime.now().isoformat(),
        "database": db_status,
        "machine_learning": {
            "algorithm": ml_status.get("algorithm"),
            "status": ml_status.get("status"),
            "accuracy": ml_status.get("accuracy"),
            "r2_score": ml_status.get("r2_score")
        },
        "system": SYSTEM_STATE
    })

# --- Venues ---
@app.route("/api/venues", methods=["GET", "POST"])
def get_venues():
    if request.method == "POST":
        data = request.get_json() or {}
        venue_id = data.get("id")
        name = data.get("name")
        if not venue_id or not name:
            return jsonify({"success": False, "message": "Venue ID and Name are required"}), 400
        
        venue_dict = {
            "id": venue_id,
            "name": name,
            "city": data.get("city", ""),
            "type": data.get("type", "custom"),
            "capacity": data.get("capacity", 5000),
            "area": data.get("area", 0),
            "gates": data.get("gates", 4),
            "zones_count": data.get("zones", 5),
            "lat": data.get("lat", 11.0168),
            "lng": data.get("lng", 76.9558),
            "is_custom": True,
            "created_at": datetime.datetime.now().isoformat()
        }
        
        # Auto-create zones for this custom venue
        zone_count = max(2, min(20, int(data.get("zones", 5))))
        cap = int(data.get("capacity", 5000))
        per_zone_cap = max(50, round(cap / zone_count))
        
        default_names = [
            "Main Entry & Ticket Gate", "Central Field & Promenade", "North Stand & Egress Artery",
            "South Pavilion & Seating", "East Wing Concourse", "West Court Promenade",
            "VIP Enclosure & Control", "Food Court & Water Stations", "Media Deck", "Emergency Muster Point"
        ]
        
        custom_zones = []
        for i in range(zone_count):
            letter = chr(65 + i)
            zid = f"zone-{letter.lower()}-{venue_id}"
            zname = f"Zone {letter}: {default_names[i] if i < len(default_names) else f'Section {letter}'}"
            cur_count = int(per_zone_cap * (0.35 + (i * 0.08) % 0.45))
            custom_zones.append({
                "id": zid,
                "code": f"ZONE {letter}",
                "name": zname,
                "venue_id": venue_id,
                "capacity": per_zone_cap,
                "current_count": cur_count,
                "entry_rate": 30 + (i * 5) % 25,
                "exit_rate": 25 + (i * 3) % 20,
                "status": "SAFE" if cur_count < per_zone_cap * 0.65 else ("MODERATE" if cur_count < per_zone_cap * 0.85 else "HIGH"),
                "access_restricted": False,
                "is_evacuation_path": (i % 2 == 1),
                "bottleneck_proximity": 0.2 + (i * 0.12) % 0.6,
                "description": f"Designated zone {letter} for {name} with monitored crowd flow.",
                "lat": 11.0168 + (i * 0.001),
                "lng": 76.9558 + (i * 0.001)
            })
            
        db.add_venue(venue_dict, custom_zones)
        return jsonify({"success": True, "venue": venue_dict, "zones": custom_zones})

    venues = db.get_venues()
    return jsonify({"venues": venues, "active_venue_id": SYSTEM_STATE["active_venue_id"]})

@app.route("/api/venues/<venue_id>", methods=["GET", "PUT", "DELETE"])
def single_venue(venue_id):
    if request.method == "DELETE":
        # Check if default venue
        if venue_id in ["palani-gathering", "meenakshi-temple"]:
            return jsonify({"success": False, "message": "Cannot delete core default template venue"}), 400
        success = db.delete_venue(venue_id)
        if SYSTEM_STATE["active_venue_id"] == venue_id:
            SYSTEM_STATE["active_venue_id"] = "palani-gathering"
        return jsonify({"success": success, "message": f"Venue '{venue_id}' deleted successfully"})
        
    elif request.method == "PUT":
        data = request.get_json() or {}
        update_fields = {}
        for k in ["name", "city", "capacity", "category", "type", "area", "length", "width", "gates", "lat", "lng", "custom_pathways"]:
            if k in data:
                update_fields[k] = data[k]
        if "capacity" in update_fields:
            update_fields["total_capacity"] = int(update_fields["capacity"])
            
        success = db.update_venue(venue_id, update_fields)
        return jsonify({"success": True, "message": "Venue updated successfully", "fields": update_fields})
        
    else:  # GET
        venues = db.get_venues()
        v = next((item for item in venues if item.get("id") == venue_id), None)
        if not v:
            return jsonify({"success": False, "message": "Venue not found"}), 404
        zones = db.get_zones(venue_id)
        return jsonify({"success": True, "venue": v, "zones": zones})

@app.route("/api/venues/<venue_id>/pathways", methods=["GET", "POST"])
def venue_pathways(venue_id):
    if request.method == "POST":
        data = request.get_json() or {}
        pathways = data.get("pathways", {})
        barricades = data.get("barricades", None)
        facilities = data.get("facilities", None)
        boundary = data.get("boundary", None)
        map_rotation = data.get("map_rotation", None)
        cad_rotation = data.get("cad_rotation", None)
        
        update_data = {"custom_pathways": pathways}
        if barricades is not None:
            update_data["barricades"] = barricades
        if facilities is not None:
            update_data["facilities"] = facilities
        if boundary is not None:
            update_data["boundary"] = boundary
        if map_rotation is not None:
            update_data["map_rotation"] = map_rotation
        if cad_rotation is not None:
            update_data["cad_rotation"] = cad_rotation
            
        db.update_venue(venue_id, update_data)
        return jsonify({
            "success": True, 
            "message": "Custom pathways and layout orientation state saved successfully", 
            "pathways": pathways,
            "barricades": barricades,
            "facilities": facilities,
            "boundary": boundary,
            "map_rotation": map_rotation,
            "cad_rotation": cad_rotation
        })
    else:
        venues = db.get_venues()
        v = next((item for item in venues if item.get("id") == venue_id), None)
        pathways = v.get("custom_pathways", {}) if v else {}
        barricades = v.get("barricades", []) if v else []
        facilities = v.get("facilities", {}) if v else {}
        boundary = v.get("boundary", []) if v else []
        map_rotation = v.get("map_rotation", None) if v else None
        cad_rotation = v.get("cad_rotation", None) if v else None
        return jsonify({
            "success": True, 
            "pathways": pathways, 
            "barricades": barricades,
            "facilities": facilities,
            "boundary": boundary,
            "map_rotation": map_rotation,
            "cad_rotation": cad_rotation
        })

@app.route("/api/venues/<venue_id>/barricades", methods=["GET", "POST"])
def venue_barricades(venue_id):
    if request.method == "POST":
        data = request.get_json() or {}
        barricades = data.get("barricades", [])
        db.update_venue(venue_id, {"barricades": barricades})
        return jsonify({"success": True, "message": "Barricades saved successfully", "barricades": barricades})
    else:
        venues = db.get_venues()
        v = next((item for item in venues if item.get("id") == venue_id), None)
        barricades = v.get("barricades", []) if v else []
        return jsonify({"success": True, "barricades": barricades})

# --- Zones & Live Predictions ---
@app.route("/api/zones", methods=["GET"])
def get_zones():
    venue_id = request.args.get("venue_id", SYSTEM_STATE["active_venue_id"])
    zones = db.get_zones(venue_id)
    
    # If no zones found and venue is a custom venue, initialize real zone records
    if not zones and str(venue_id).startswith("custom-"):
        # Check if venue exists in db
        existing_venues = db.get_venues()
        v_match = next((v for v in existing_venues if v.get("id") == venue_id), None)
        cap = v_match.get("capacity", 5000) if v_match else 5000
        z_count = v_match.get("zones_count", 5) if v_match else 5
        per_zone_cap = max(50, round(cap / z_count))
        v_lat = float(v_match.get("lat", 11.677193)) if v_match else 11.6811
        v_lng = float(v_match.get("lng", 78.123532)) if v_match else 78.1368
        
        default_names = [
            "Main Entry & Ticket Gate", "Central Field & Promenade", "North Stand & Egress Artery",
            "South Pavilion & Seating", "East Wing Concourse", "West Court Promenade",
            "VIP Enclosure & Control", "Food Court & Water Stations", "Media Deck", "Emergency Muster Point"
        ]
        
        dynamic_zones = []
        for i in range(z_count):
            letter = chr(65 + i)
            zid = f"zone-{letter.lower()}-{venue_id}"
            zname = f"Zone {letter}: {default_names[i] if i < len(default_names) else f'Section {letter}'}"
            dynamic_zones.append({
                "id": zid,
                "code": f"ZONE {letter}",
                "name": zname,
                "venue_id": venue_id,
                "capacity": per_zone_cap,
                "current_count": 0,
                "entry_rate": 0,
                "exit_rate": 0,
                "status": "SAFE",
                "access_restricted": False,
                "is_evacuation_path": (i % 2 == 1),
                "bottleneck_proximity": round(0.15 + (i * 0.1) % 0.6, 2),
                "description": f"Live hardware monitored zone {letter}.",
                "lat": v_lat + (i * 0.0005),
                "lng": v_lng + (i * 0.0005)
            })
        for z in dynamic_zones:
            db.db.zones.update_one({"id": z["id"]}, {"$set": z}, upsert=True)
        zones = dynamic_zones

    # Enrich each zone with live Random Forest prediction
    enriched_zones = []
    for zone in zones:
        prediction = predictor.predict_zone(zone)
        zone_copy = dict(zone)
        zone_copy["prediction"] = prediction
        # If in emergency mode, mark safe evacuation paths
        if SYSTEM_STATE["emergency_mode"]:
            if zone_copy.get("is_evacuation_path"):
                zone_copy["emergency_guidance"] = "ACTIVE EVACUATION ARTERY"
            else:
                zone_copy["emergency_guidance"] = "RESTRICTED - REDIRECT TO EXITS"
        enriched_zones.append(zone_copy)
        
    return jsonify({"zones": enriched_zones, "emergency_mode": SYSTEM_STATE["emergency_mode"]})

# --- Routes & Google Maps Paths ---
@app.route("/api/routes", methods=["GET"])
def get_routes():
    venue_id = request.args.get("venue_id", SYSTEM_STATE["active_venue_id"])
    routes = db.get_routes(venue_id)
    # In emergency mode, highlight evacuation routes
    if SYSTEM_STATE["emergency_mode"]:
        for r in routes:
            if "Bypass" in r["name"] or "Parking" in r["name"] or "Exit" in r["name"]:
                r["tag"] = "EVACUATION_ROUTE"
                r["color"] = "#10b981"
                r["explainable_reason"] = "DESIGNATED RAPID EVACUATION CORRIDOR TO OPEN SAFETY GROUNDS."
            else:
                r["tag"] = "AVOID"
                r["color"] = "#ef4444"
                r["explainable_reason"] = "RESTRICTED DURING EVACUATION. PROCEED TO EXTERIOR."
    return jsonify({"routes": routes, "venue_id": venue_id})

# ==================== DATA MODE & HARDWARE ENDPOINTS ====================

@app.route("/api/system/mode", methods=["GET", "POST"])
def system_mode():
    return jsonify({
        "data_mode": "real",
        "database_name": db.db.name if db.db is not None else "",
        "database_status": db.get_status()
    })

@app.route("/api/system/reset_real_db", methods=["POST"])
def reset_real_db():
    return jsonify({
        "success": True,
        "message": "Real database active. Ready for live hardware integration."
    })

@app.route("/api/system/network_ip", methods=["GET"])
def get_network_ip():
    """Returns local network IP address for rendering Mobile Visitor QR code."""
    local_ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    return jsonify({"local_ip": local_ip, "port": PORT, "visitor_url": f"http://{local_ip}:{PORT}/?role=visitor"})

@app.route("/api/sensors/register", methods=["POST"])
def register_esp32_sensor():
    """Manual & automatic registration endpoint for real ESP32 hardware units."""
    data = request.get_json() or {}
    sensor_id = data.get("sensor_id", "").strip() or f"ESP32-GATE-{int(datetime.datetime.now().timestamp())}"
    zone_id = data.get("zone_id", "zone-a")
    zone_name = data.get("zone_name", "Main Entry Gate")
    ip_address = data.get("ip_address", request.remote_addr)
    mac_address = data.get("mac_address", "24:0A:C4:XX:XX:XX")
    controller = data.get("controller", "ESP32-WROOM-32D")
    sensor_type = data.get("sensor_type", "VL53L0X Time-of-Flight (ToF)")

    sensor_doc = {
        "id": sensor_id,
        "zone_id": zone_id,
        "zone_name": zone_name,
        "ip_address": ip_address,
        "mac_address": mac_address,
        "controller": controller,
        "sensor_type": sensor_type,
        "communication": "Wi-Fi 802.11 b/g/n + REST API",
        "people_in": 0,
        "people_out": 0,
        "current_count": 0,
        "status": "ONLINE",
        "battery_pct": 100,
        "signal_dbm": -50,
        "tof_distance_mm_a": 1200,
        "tof_distance_mm_b": 1200,
        "firmware_version": "v4.0.1-ESP32-ToF-RealHardware",
        "last_ping": datetime.datetime.now().isoformat()
    }

    db.db.sensors.update_one({"id": sensor_id}, {"$set": sensor_doc}, upsert=True)
    return jsonify({"success": True, "sensor": sensor_doc, "message": f"ESP32 unit {sensor_id} registered successfully"})

@app.route("/api/sensors/count", methods=["POST"])
def esp32_count_telemetry():
    """Alias ingestion endpoint for ESP32 hardware sending count telemetry."""
    return sensor_telemetry()

@app.route("/api/sensors/<sensor_id>", methods=["DELETE"])
def delete_esp32_sensor(sensor_id):
    db.db.sensors.delete_one({"id": sensor_id})
    return jsonify({"success": True, "message": f"Sensor {sensor_id} removed"})

# --- Sensors (ESP32 + VL53L0X ToF) ---
@app.route("/api/sensors", methods=["GET"])
def get_sensors():
    venue_id = request.args.get("venue_id", SYSTEM_STATE["active_venue_id"])
    sensors = db.get_sensors(venue_id)
    return jsonify({"sensors": sensors, "data_mode": "real", "venue_id": venue_id})

@app.route("/api/crowd", methods=["POST"])
def receive_crowd():
    """
    Dedicated endpoint for the ESP32-S3 Dual VL53L0X prototype.
    Receives JSON with entryCount, exitCount, currentCrowd, capacity, etc.
    """
    data = request.get_json(silent=True) or {}
    print(f"[FlowNavigator ESP32-S3] Telemetry received from prototype: {data}")

    current_cnt = int(data.get("currentCrowd") if "currentCrowd" in data else data.get("current_count", 0))
    cap_limit = int(data.get("capacity", 10))
    gate_st = data.get("gateStatus") or data.get("gate_status") or (
        "GATE_A_CLOSED_GATE_B_OPEN" if current_cnt >= cap_limit else "GATE_A_OPEN_GATE_B_CLOSED"
    )

    # Map prototype payload to standard telemetry fields
    mapped_data = {
        "sensor_id": data.get("sensor_id") or "ESP32-S3-VL53L0X-GATE",
        "zone_id": data.get("zone_id") or "zone-a-sona-college",
        "venue_id": data.get("venue_id") or "sona-college",
        "people_in": int(data.get("entryCount") if "entryCount" in data else data.get("people_in", 0)),
        "people_out": int(data.get("exitCount") if "exitCount" in data else data.get("people_out", 0)),
        "current_count": current_cnt,
        "tof_distance_mm_a": int(float(data.get("entryDistanceCm", 50)) * 10) if data.get("entryDistanceCm") is not None else 500,
        "tof_distance_mm_b": int(float(data.get("exitDistanceCm", 50)) * 10) if data.get("exitDistanceCm") is not None else 500,
        "battery_pct": 100,
        "signal_dbm": -42,
        "status": "ONLINE",
        "hardware_status": data.get("status", "ENTRY_ALLOWED"),
        "gate_status": gate_st,
        "last_event": data.get("lastEvent", "STARTED"),
        "capacity_limit": cap_limit
    }

    # Pass through to standard sensor_telemetry processing
    return process_sensor_telemetry(mapped_data)

def process_sensor_telemetry(data):
    sensor_id = data.get("sensor_id", "ESP32-S3-VL53L0X-GATE")
    people_in = int(data.get("people_in", 0))
    people_out = int(data.get("people_out", 0))
    current_count = int(data.get("current_count", max(0, people_in - people_out)))
    tof_a = data.get("tof_distance_mm_a", 450)
    tof_b = data.get("tof_distance_mm_b", 450)
    battery_pct = data.get("battery_pct", 98)
    signal_dbm = data.get("signal_dbm", -42)
    zone_id = data.get("zone_id", "zone-a-sona-college")
    venue_id = data.get("venue_id", "sona-college")
    capacity_limit = int(data.get("capacity_limit", 10))
    gate_status = data.get("gate_status") or (
        "GATE_A_CLOSED_GATE_B_OPEN" if current_count >= capacity_limit else "GATE_A_OPEN_GATE_B_CLOSED"
    )

    # Sync to global system state
    is_closed = ("GATE_A_CLOSED" in gate_status) or (current_count >= capacity_limit)
    SYSTEM_STATE["gate_status"] = gate_status
    SYSTEM_STATE["gate_a"] = "CLOSED" if is_closed else "OPEN"
    SYSTEM_STATE["gate_b"] = "OPEN" if is_closed else "CLOSED"
    SYSTEM_STATE["gate_crowd"] = current_count
    SYSTEM_STATE["gate_capacity"] = capacity_limit

    # Update sensor in MongoDB
    db.update_sensor_telemetry(
        sensor_id=sensor_id,
        people_in=people_in,
        people_out=people_out,
        current_count=current_count,
        tof_dist_a=tof_a,
        tof_dist_b=tof_b,
        battery_pct=battery_pct,
        signal_dbm=signal_dbm
    )

    # Attach hardware and venue metadata to the sensor
    db.db.sensors.update_one(
        {"id": sensor_id},
        {"$set": {
            "venue_id": venue_id,
            "zone_id": zone_id,
            "controller": "ESP32-S3 DevKit",
            "sensor_type": "Dual VL53L0X ToF (TwoWire 0 & 1)",
            "hardware_status": data.get("hardware_status", "ENTRY_ALLOWED"),
            "gate_status": gate_status,
            "last_event": data.get("last_event", "ACTIVE"),
            "capacity_limit": capacity_limit,
            "zone_name": "Sona Main Entrance Gate"
        }},
        upsert=True
    )

    # Update matching zone in MongoDB
    zone = db.get_zone(zone_id)
    if not zone and zone_id == "zone-a-sona-college":
        zone = {
            "id": "zone-a-sona-college",
            "code": "ZONE A",
            "name": "Sona College Main Gate",
            "venue_id": "sona-college",
            "capacity": capacity_limit,
            "current_count": current_count,
            "entry_rate": 35,
            "exit_rate": 30,
            "status": "SAFE"
        }
        db.db.zones.update_one({"id": zone["id"]}, {"$set": zone}, upsert=True)

    if zone:
        capacity = max(1, int(zone.get("capacity", capacity_limit)))
        ratio = current_count / capacity
        if ratio >= 1.0 or current_count >= 10:
            st = "CRITICAL"
        elif ratio >= 0.8:
            st = "HIGH"
        elif ratio >= 0.5:
            st = "MODERATE"
        else:
            st = "SAFE"

        db.update_zone_count(zone_id, current_count, status=st)

    # Sync venue current total crowd
    if db.db is not None:
        db.db.venues.update_one(
            {"id": venue_id},
            {"$set": {"current_total_crowd": current_count}}
        )

    # Update dynamic routing for Sona College based on gate closure (support all matching route IDs)
    if is_closed:
        db.db.routes.update_many(
            {"id": {"$in": ["route-sona-direct", "route-sona-main"]}},
            {"$set": {
                "status": "CRITICAL",
                "tag": "CLOSED",
                "color": "#ef4444",
                "occupancy_percentage": 100,
                "explainable_reason": "Gate A CLOSED: Venue A capacity reached (10/10). Automatic servo barrier locked. Divert to Gate B."
            }}
        )
        db.db.routes.update_many(
            {"id": {"$in": ["route-sona-venue-b", "route-sona-diversion"]}},
            {"$set": {
                "status": "SAFE",
                "tag": "RECOMMENDED",
                "color": "#10b981",
                "explainable_reason": "Gate B OPEN: Automated diversion corridor active. Proceed to Venue B."
            }}
        )
    else:
        occ_pct = min(95, int((current_count / max(1, capacity_limit)) * 100))
        db.db.routes.update_many(
            {"id": {"$in": ["route-sona-direct", "route-sona-main"]}},
            {"$set": {
                "status": "SAFE",
                "tag": "RECOMMENDED",
                "color": "#10b981",
                "occupancy_percentage": occ_pct,
                "explainable_reason": "Gate A OPEN: Normal entry permitted. Monitored by ESP32 VL53L0X sensors."
            }}
        )
        db.db.routes.update_many(
            {"id": {"$in": ["route-sona-venue-b", "route-sona-diversion"]}},
            {"$set": {
                "status": "SAFE",
                "tag": "ALTERNATIVE",
                "color": "#0284c7",
                "explainable_reason": "Gate B in standby. Ready for automatic diversion when Gate A reaches capacity."
            }}
        )

    return jsonify({
        "success": True,
        "status": "success",
        "message": "Crowd data received",
        "sensor_id": sensor_id,
        "current_count": current_count,
        "people_in": people_in,
        "people_out": people_out,
        "timestamp": datetime.datetime.now().isoformat()
    }), 200

@app.route("/api/sensors/telemetry", methods=["POST"])
def sensor_telemetry():
    """
    Primary ingestion endpoint for ESP32 edge microcontrollers.
    Receives JSON with VL53L0X distance readings and headcount delta.
    """
    data = request.get_json(silent=True) or {}
    if not data.get("sensor_id") and not data.get("entryCount"):
        return jsonify({"error": "sensor_id is required"}), 400

    # If payload comes from ESP32 prototype with entryCount/currentCrowd
    if "entryCount" in data or "currentCrowd" in data:
        data["people_in"] = int(data.get("entryCount", 0))
        data["people_out"] = int(data.get("exitCount", 0))
        data["current_count"] = int(data.get("currentCrowd", 0))
        data["sensor_id"] = data.get("sensor_id", "ESP32-S3-VL53L0X-GATE")
        data["zone_id"] = data.get("zone_id", "zone-a-sona-college")
        data["venue_id"] = data.get("venue_id", "sona-college")

    return process_sensor_telemetry(data)

@app.route("/api/sensors/simulate", methods=["POST"])
def simulate_sensor_tick():
    """
    Interactive endpoint for the UI dashboard to simulate ESP32 + VL53L0X
    pedestrian detections (entry, exit, or burst noise).
    """
    data = request.get_json() or {}
    sensor_id = data.get("sensor_id", "SENSOR-ESP32-001")
    event_type = data.get("event", "entry") # 'entry', 'exit', or 'burst'
    
    sensor = db.get_sensor(sensor_id)
    if not sensor:
        sensor = {
            "people_in": 0,
            "people_out": 0,
            "current_count": 0,
            "zone_id": "zone-a"
        }

    people_in = sensor.get("people_in", 0)
    people_out = sensor.get("people_out", 0)

    if event_type == "entry":
        people_in += 1
        tof_a, tof_b = 380, 1100  # Sensor A triggered first
    elif event_type == "exit":
        people_out += 1
        tof_a, tof_b = 1150, 420  # Sensor B triggered first
    elif event_type == "burst":
        people_in += 15
        tof_a, tof_b = 310, 330
    else:
        tof_a, tof_b = 1200, 1200

    current_count = max(0, people_in - people_out)

    db.update_sensor_telemetry(
        sensor_id=sensor_id,
        people_in=people_in,
        people_out=people_out,
        current_count=current_count,
        tof_dist_a=tof_a,
        tof_dist_b=tof_b
    )

    zone_id = sensor.get("zone_id", "zone-a")
    zone = db.get_zone(zone_id)
    if zone:
        cap = zone.get("capacity", 800)
        ratio = current_count / cap
        st = "CRITICAL" if ratio > 0.9 else "HIGH" if ratio > 0.75 else "MODERATE" if ratio > 0.5 else "SAFE"
        db.update_zone_count(zone_id, current_count, status=st)

    return jsonify({
        "status": "success",
        "sensor_id": sensor_id,
        "event": event_type,
        "current_count": current_count,
        "people_in": people_in,
        "people_out": people_out,
        "tof_a": tof_a,
        "tof_b": tof_b
    })

# --- ML & Random Forest Predictions ---
@app.route("/api/predict/zone", methods=["POST"])
def predict_zone():
    data = request.get_json() or {}
    prediction = predictor.predict_zone(data)
    # Log prediction to MongoDB
    db.log_prediction({
        "timestamp": datetime.datetime.now().isoformat(),
        "input": data,
        "prediction": prediction
    })
    return jsonify(prediction)

@app.route("/api/predict/model-info", methods=["GET"])
def model_info():
    info = predictor.get_model_info()
    return jsonify(info)

# --- Analytics Trends ---
@app.route("/api/analytics/trends", methods=["GET"])
def get_analytics():
    # Generate continuous trend points
    now = datetime.datetime.now()
    trends = []
    base_crowd = 9000
    for i in range(12, 0, -1):
        t = now - datetime.timedelta(hours=i)
        time_str = t.strftime("%H:%M")
        factor = 1.0 + (0.3 * (1 if 8 <= t.hour <= 12 or 16 <= t.hour <= 20 else -0.1))
        crowd = int(base_crowd * factor + (i * 280))
        trends.append({
            "time": time_str,
            "total_crowd": crowd,
            "entries": int(180 * factor),
            "exits": int(140 * factor),
            "route_a_wait": round(15 * factor, 1),
            "route_b_wait": round(10 * factor, 1),
            "route_c_wait": round(5 * factor, 1),
            "route_d_wait": round(7 * factor, 1)
        })
    return jsonify({"trends": trends})

# --- Alerts & Emergency ---
@app.route("/api/alerts", methods=["GET"])
def get_alerts():
    alerts = db.get_alerts()
    return jsonify({"alerts": alerts})

@app.route("/api/emergency/toggle", methods=["POST"])
def toggle_emergency():
    data = request.get_json() or {}
    SYSTEM_STATE["emergency_mode"] = data.get("active", not SYSTEM_STATE["emergency_mode"])
    
    if SYSTEM_STATE["emergency_mode"]:
        SYSTEM_STATE["gate_status"] = "EMERGENCY_EVACUATION_ALL_GATES_OPEN"
        SYSTEM_STATE["gate_a"] = "OPEN"
        SYSTEM_STATE["gate_b"] = "OPEN"
        new_alert = {
            "id": f"alert-emergency-{int(datetime.datetime.now().timestamp())}",
            "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
            "title": "🚨 EMERGENCY VENUE EVACUATION BROADCAST",
            "message": "Immediate evacuation triggered. All turnstiles opened outward. Express egress channels activated.",
            "severity": "emergency",
            "read": False,
            "resolved": False
        }
        db.add_alert(new_alert)
    else:
        SYSTEM_STATE["gate_status"] = "GATE_A_OPEN_GATE_B_CLOSED"
        SYSTEM_STATE["gate_a"] = "OPEN"
        SYSTEM_STATE["gate_b"] = "CLOSED"
        new_alert = {
            "id": f"alert-emergency-clear-{int(datetime.datetime.now().timestamp())}",
            "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
            "title": "✅ EMERGENCY PROTOCOL DEACTIVATED",
            "message": "Evacuation cleared by Ground Command. Normal gate operations and standard visitor pathways restored.",
            "severity": "info",
            "read": False,
            "resolved": True
        }
        db.add_alert(new_alert)

    return jsonify({
        "status": "success",
        "emergency_mode": SYSTEM_STATE["emergency_mode"]
    })

# --- Pre-Event Smart Planner (AI + Heuristic) ---
@app.route("/api/planner/generate", methods=["POST"])
def generate_event_plan():
    data = request.get_json() or {}
    expected_crowd = int(data.get("expected_crowd", 15000))
    zones_count = int(data.get("zones_count", 6))
    entrances = int(data.get("entrances_count", 3))
    exits = int(data.get("exits_count", 4))
    event_name = data.get("event_name", "Grand Annual Festival")
    
    # Compute optimal sensor placement and safe throughput
    sensors_needed = entrances * 2 + exits * 2 + (zones_count * 2)
    safe_hourly_throughput = (entrances * 1800) + (exits * 2200)
    risk_level = "HIGH" if expected_crowd > 25000 else "MEDIUM" if expected_crowd > 10000 else "LOW"
    
    plan = {
        "event_name": event_name,
        "risk_assessment": {
            "overall_risk_level": risk_level,
            "summary": f"Calculated capacity profile for {expected_crowd:,} attendees across {zones_count} designated zones.",
            "high_risk_zones": ["Sanctum Portal", "Central Staircase", "Main Turnstile Plaza"]
        },
        "recommended_sensors_count": sensors_needed,
        "sensor_placements": [
            {"location": "Main Entrance Gate A & B", "reason": "Dual VL53L0X ToF for high-accuracy doorway influx counting."},
            {"location": "Inner Sanctum Chokepoint", "reason": "Sub-millimeter ToF monitoring for anti-crush surge detection."},
            {"location": "South Bypass Egress Arteries", "reason": "Monitor diversion lane absorption capacity."}
        ],
        "suggested_route_distribution": [
            {"route_name": "Route C Express Bypass", "allocation_percentage": 50, "note": "Primary guided flow"},
            {"route_name": "Route B West Corridor", "allocation_percentage": 35, "note": "Secondary managed corridor"},
            {"route_name": "Route A Direct Core", "allocation_percentage": 15, "note": "Throttled access only"}
        ],
        "staff_deployment": [
            {"area": "Main Plaza Turnstiles", "personnel_needed": 6, "primary_task": "Queue marshalling & gate balancing"},
            {"area": "Sanctum Bottleneck", "personnel_needed": 8, "primary_task": "Surge dampening & barrier control"},
            {"area": "Emergency Medical Bay", "personnel_needed": 4, "primary_task": "First-aid readiness & hydration"}
        ]
    }
    return jsonify(plan)

# ==================== CROWDFLOW AI GROUND PLANNER ENDPOINTS ====================

@app.route("/api/crowdflow/generate", methods=["POST"])
def crowdflow_generate():
    try:
        data = request.get_json() or {}
        plan = crowdflow_engine.generate_plan(data)
        return jsonify({"success": True, "plan": plan})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/crowdflow/save-project", methods=["POST"])
def crowdflow_save_project():
    try:
        data = request.get_json() or {}
        project = data.get("project") or data
        project_id = project.get("project_id") or str(uuid.uuid4())[:8]
        project["project_id"] = project_id
        project["saved_at"] = datetime.datetime.now().isoformat()
        
        # Save to database
        if db.db is not None:
            db.db.crowdflow_projects.update_one(
                {"project_id": project_id},
                {"$set": project},
                upsert=True
            )
        return jsonify({"success": True, "project_id": project_id, "message": "Project saved successfully"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

# ==================== POINT-BASED VENUE DIAGRAM GENERATOR ====================

@app.route("/api/venues/auto-generate-layout", methods=["POST"])
def auto_generate_venue_layout():
    try:
        data = request.get_json() or {}
        layout = crowdflow_engine.generate_layout_from_points(data)
        if not layout.get("success"):
            return jsonify(layout), 400

        venue_id = data.get("venue_id", "custom-venue")
        # Save into active database
        if db.db is not None:
            db.db.venues.update_one(
                {"id": venue_id},
                {"$set": {
                    "marked_points": data.get("points", []),
                    "generated_layout": layout,
                    "last_generated_at": datetime.datetime.now().isoformat()
                }},
                upsert=True
            )
            # Also register in crowdflow_projects for CAD explorer
            db.db.crowdflow_projects.update_one(
                {"project_id": f"layout-{venue_id}"},
                {"$set": {
                    "project_id": f"layout-{venue_id}",
                    "venue_id": venue_id,
                    "event_name": data.get("venue_name", "Venue Ground Layout"),
                    "plan": layout,
                    "saved_at": datetime.datetime.now().isoformat()
                }},
                upsert=True
            )
        return jsonify({"success": True, "layout": layout, "message": "Venue diagram generated and saved successfully"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/venues/layout/<venue_id>", methods=["GET"])
def get_venue_layout(venue_id):
    try:
        if db.db is not None:
            venue = db.db.venues.find_one({"id": venue_id}, {"_id": 0})
            if venue and "generated_layout" in venue:
                return jsonify({"success": True, "layout": venue["generated_layout"]})
        return jsonify({"success": False, "message": "No generated layout found for this venue"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/crowdflow/projects", methods=["GET"])
def crowdflow_get_projects():
    try:
        projects = []
        if db.db is not None:
            for p in db.db.crowdflow_projects.find({}, {"_id": 0}):
                projects.append(p)
        return jsonify({"success": True, "projects": projects, "total": len(projects)})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "projects": []}), 500

@app.route("/api/crowdflow/projects/<project_id>", methods=["GET"])
def crowdflow_get_project(project_id):
    try:
        if db.db is not None:
            project = db.db.crowdflow_projects.find_one({"project_id": project_id}, {"_id": 0})
            if project:
                return jsonify({"success": True, "project": project})
        return jsonify({"success": False, "error": "Project not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/crowdflow/projects/<project_id>", methods=["DELETE"])
def crowdflow_delete_project(project_id):
    try:
        if db.db is not None:
            res = db.db.crowdflow_projects.delete_one({"project_id": project_id})
            if res.deleted_count > 0:
                return jsonify({"success": True, "message": "Project deleted successfully"})
        return jsonify({"success": False, "error": "Project not found"}), 404
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/crowdflow/upload-image", methods=["POST"])
def crowdflow_upload_image():
    try:
        if 'image' not in request.files:
            return jsonify({"success": False, "error": "No file uploaded"}), 400
        file = request.files['image']
        if file.filename == '':
            return jsonify({"success": False, "error": "Empty filename"}), 400
        
        from werkzeug.utils import secure_filename
import utils.transport
import utils.session
        filename = f"blueprint_{int(datetime.datetime.now().timestamp())}_{secure_filename(file.filename)}"
        upload_folder = os.path.join(app.static_folder, 'uploads')
        os.makedirs(upload_folder, exist_ok=True)
        filepath = os.path.join(upload_folder, filename)
        file.save(filepath)
        
        file_url = f"/static/uploads/{filename}"
        return jsonify({"success": True, "image_url": file_url, "filename": filename})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# --- Google Maps Configuration ---
@app.route("/api/maps/config", methods=["GET"])
def maps_config():
    return jsonify({
        "google_maps_api_key": GOOGLE_MAPS_API_KEY,
        "has_custom_key": bool(GOOGLE_MAPS_API_KEY and GOOGLE_MAPS_API_KEY != "MY_GOOGLE_MAPS_API_KEY"),
        "default_center": {
            "lat": 10.4534,
            "lng": 77.5186,
            "name": "Palani Pilgrimage Grounds"
        },
        "venues_coordinates": [
            {"id": "palani-gathering", "name": "Palani Pilgrimage", "lat": 10.4534, "lng": 77.5186, "zoom": 17},
            {"id": "meenakshi-temple", "name": "Meenakshi Temple", "lat": 9.9195, "lng": 78.1193, "zoom": 17},
            {"id": "chennai-stadium", "name": "Jawaharlal Nehru Stadium", "lat": 13.0827, "lng": 80.2707, "zoom": 17},
            {"id": "central-transit-hub", "name": "Central Metro Hub", "lat": 13.0837, "lng": 80.2755, "zoom": 17}
        ]
    })

if __name__ == "__main__":
    print(f"==================================================")
    print(f"  FlowNavigator Server running on http://127.0.0.1:{PORT}")
    print(f"  Tech Stack:")
    print(f"  - Sensors: VL53L0X ToF Sensors")
    print(f"  - Controller: ESP32 (Wi-Fi + REST API)")
    print(f"  - ML/Prediction: Python Random Forest")
    print(f"  - Backend: Flask")
    print(f"  - Database: MongoDB")
    print(f"  - Frontend: HTML + CSS + JavaScript")
    print(f"  - Maps: Google Maps Platform")
    print(f"  - Deployment: Vercel Ready")
    print(f"==================================================")
    app.run(host="0.0.0.0", port=PORT, debug=True)
