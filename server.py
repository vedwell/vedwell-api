from fastapi import FastAPI, APIRouter, HTTPException, Depends, status, Response, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional
from datetime import datetime, timedelta
from bson import ObjectId
import os
import logging
from pathlib import Path
import bcrypt
import jwt
import socketio
from io import BytesIO
from reportlab.lib.pagesizes import letter, A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.enums import TA_CENTER, TA_RIGHT, TA_LEFT
import openpyxl
from openpyxl.styles import Font, Alignment, PatternFill
import base64
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# JWT Configuration - SECRET_KEY must be set in environment
SECRET_KEY = os.environ['SECRET_KEY']
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 24 * 7  # 1 week

# Security
security = HTTPBearer()

# Rate Limiter - production settings
limiter = Limiter(key_func=get_remote_address)

# CORS - Allow all origins for mobile app compatibility
# Expo Go and React Native apps require permissive CORS

# Create the main app
app = FastAPI(
    title="Vedwell Sales Order System",
    description="Production API for Vedwell Sales Order Collection System",
    version="1.0.0"
)

# Add rate limit exception handler
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Create Socket.IO server
sio = socketio.AsyncServer(
    async_mode='asgi',
    cors_allowed_origins='*',
    logger=False,
    engineio_logger=False
)

# Mount Socket.IO to app
socket_io_app = socketio.ASGIApp(
    sio,
    socketio_path='/socket.io'
)

# Create API router
api_router = APIRouter(prefix="/api")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# ==================== MODELS ====================

class PyObjectId(ObjectId):
    @classmethod
    def __get_validators__(cls):
        yield cls.validate

    @classmethod
    def validate(cls, v):
        if not ObjectId.is_valid(v):
            raise ValueError("Invalid ObjectId")
        return ObjectId(v)

    @classmethod
    def __get_pydantic_json_schema__(cls, field_schema):
        field_schema.update(type="string")

class UserCreate(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: str = "sales"  # admin or sales
    mobile: Optional[str] = None
    area: Optional[str] = None

class UserUpdate(BaseModel):
    email: Optional[EmailStr] = None
    password: Optional[str] = None
    name: Optional[str] = None
    role: Optional[str] = None
    active: Optional[bool] = None
    mobile: Optional[str] = None
    area: Optional[str] = None

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class UserResponse(BaseModel):
    id: str
    email: str
    name: str
    role: str
    created_at: datetime

class ProductCreate(BaseModel):
    name: str
    description: str
    price: float
    unit: str  # boxes or pcs
    image: Optional[str] = None  # base64
    category: str
    sku: Optional[str] = None  # SKU/Size

class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    unit: Optional[str] = None
    image: Optional[str] = None
    category: Optional[str] = None
    sku: Optional[str] = None
    active: Optional[bool] = None

class ProductResponse(BaseModel):
    id: str
    name: str
    description: str
    price: float
    unit: str
    image: Optional[str] = None
    category: str
    sku: Optional[str] = None
    active: bool
    created_at: datetime

class CustomerCreate(BaseModel):
    shop_name: str
    mobile: str
    address: str

class CustomerResponse(BaseModel):
    id: str
    shop_name: str
    mobile: str
    address: str
    sales_person_id: str
    sales_person_name: str
    created_at: datetime

class OrderItem(BaseModel):
    product_id: str
    product_name: str
    quantity: float
    price: float
    unit: str
    subtotal: float

class OrderCreate(BaseModel):
    customer_id: str
    items: List[OrderItem]
    total_amount: float

class OrderStatusUpdate(BaseModel):
    status: str  # approved or rejected
    rejection_reason: Optional[str] = None

class OrderResponse(BaseModel):
    id: str
    order_number: str
    customer_id: str
    customer_details: dict
    sales_person_id: str
    sales_person_name: str
    items: List[OrderItem]
    total_amount: float
    status: str
    rejection_reason: Optional[str] = None
    created_at: datetime
    updated_at: datetime

# ==================== AUTH UTILITIES ====================

def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))

def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        token = credentials.credentials
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        
        user = await db.users.find_one({"_id": ObjectId(user_id)})
        if user is None:
            raise HTTPException(status_code=401, detail="User not found")
        
        return user
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.JWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

async def require_admin(current_user: dict = Depends(get_current_user)):
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user

# ==================== AUTH ENDPOINTS ====================

@api_router.post("/auth/register", response_model=UserResponse)
async def register(user_data: UserCreate):
    # Check if user exists
    existing_user = await db.users.find_one({"email": user_data.email})
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Validate role
    if user_data.role not in ["admin", "sales"]:
        raise HTTPException(status_code=400, detail="Invalid role")
    
    # Create user
    user_dict = {
        "email": user_data.email,
        "password": hash_password(user_data.password),
        "name": user_data.name,
        "role": user_data.role,
        "created_at": datetime.utcnow()
    }
    
    result = await db.users.insert_one(user_dict)
    user_dict["_id"] = result.inserted_id
    
    return UserResponse(
        id=str(user_dict["_id"]),
        email=user_dict["email"],
        name=user_dict["name"],
        role=user_dict["role"],
        created_at=user_dict["created_at"]
    )

@api_router.post("/auth/login")
@limiter.limit("10/minute")  # Rate limit: 10 login attempts per minute per IP
async def login(request: Request, credentials: UserLogin):
    user = await db.users.find_one({"email": credentials.email})
    if not user or not verify_password(credentials.password, user["password"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    
    # Check if user is active
    if user.get("active", True) == False:
        raise HTTPException(status_code=403, detail="Account has been deactivated")
    
    token = create_access_token({"sub": str(user["_id"]), "role": user["role"]})
    
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": str(user["_id"]),
            "email": user["email"],
            "name": user["name"],
            "role": user["role"]
        }
    }

@api_router.get("/auth/me", response_model=UserResponse)
async def get_me(current_user: dict = Depends(get_current_user)):
    return UserResponse(
        id=str(current_user["_id"]),
        email=current_user["email"],
        name=current_user["name"],
        role=current_user["role"],
        created_at=current_user["created_at"]
    )

# ==================== USER MANAGEMENT ENDPOINTS (ADMIN ONLY) ====================

@api_router.get("/users", response_model=List[UserResponse])
async def get_all_users(admin: dict = Depends(require_admin)):
    users = await db.users.find({"active": {"$ne": False}}).to_list(1000)
    return [
        UserResponse(
            id=str(u["_id"]),
            email=u["email"],
            name=u["name"],
            role=u["role"],
            created_at=u["created_at"]
        ) for u in users
    ]

@api_router.post("/users", response_model=UserResponse)
async def create_user(user_data: UserCreate, admin: dict = Depends(require_admin)):
    # Check if user exists
    existing_user = await db.users.find_one({"email": user_data.email})
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Validate role
    if user_data.role not in ["admin", "sales"]:
        raise HTTPException(status_code=400, detail="Invalid role")
    
    # Create user
    user_dict = {
        "email": user_data.email,
        "password": hash_password(user_data.password),
        "name": user_data.name,
        "role": user_data.role,
        "active": True,
        "created_at": datetime.utcnow()
    }
    
    result = await db.users.insert_one(user_dict)
    user_dict["_id"] = result.inserted_id
    
    return UserResponse(
        id=str(user_dict["_id"]),
        email=user_dict["email"],
        name=user_dict["name"],
        role=user_dict["role"],
        created_at=user_dict["created_at"]
    )

@api_router.put("/users/{user_id}", response_model=UserResponse)
async def update_user(user_id: str, user_update: UserUpdate, admin: dict = Depends(require_admin)):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    
    update_data = {}
    if user_update.email:
        update_data["email"] = user_update.email
    if user_update.password:
        update_data["password"] = hash_password(user_update.password)
    if user_update.name:
        update_data["name"] = user_update.name
    if user_update.role:
        if user_update.role not in ["admin", "sales"]:
            raise HTTPException(status_code=400, detail="Invalid role")
        update_data["role"] = user_update.role
    if user_update.active is not None:
        update_data["active"] = user_update.active
    
    if not update_data:
        raise HTTPException(status_code=400, detail="No update data provided")
    
    result = await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": update_data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    
    user = await db.users.find_one({"_id": ObjectId(user_id)})
    
    return UserResponse(
        id=str(user["_id"]),
        email=user["email"],
        name=user["name"],
        role=user["role"],
        created_at=user["created_at"]
    )

@api_router.delete("/users/{user_id}")
async def deactivate_user(user_id: str, admin: dict = Depends(require_admin)):
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=400, detail="Invalid user ID")
    
    # Don't allow admin to deactivate themselves
    if str(admin["_id"]) == user_id:
        raise HTTPException(status_code=400, detail="Cannot deactivate your own account")
    
    result = await db.users.update_one(
        {"_id": ObjectId(user_id)},
        {"$set": {"active": False}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="User not found")
    
    return {"message": "User deactivated successfully"}

# ==================== PRODUCT ENDPOINTS ====================

@api_router.get("/products", response_model=List[ProductResponse])
async def get_products(current_user: dict = Depends(get_current_user)):
    products = await db.products.find({"active": True}).to_list(1000)
    return [
        ProductResponse(
            id=str(p["_id"]),
            name=p["name"],
            description=p["description"],
            price=p["price"],
            unit=p["unit"],
            image=p.get("image"),
            category=p["category"],
            sku=p.get("sku"),
            active=p["active"],
            created_at=p["created_at"]
        ) for p in products
    ]

@api_router.post("/products", response_model=ProductResponse)
async def create_product(product: ProductCreate, admin: dict = Depends(require_admin)):
    product_dict = {
        **product.dict(),
        "active": True,
        "created_at": datetime.utcnow()
    }
    
    result = await db.products.insert_one(product_dict)
    product_dict["_id"] = result.inserted_id
    
    return ProductResponse(
        id=str(product_dict["_id"]),
        name=product_dict["name"],
        description=product_dict["description"],
        price=product_dict["price"],
        unit=product_dict["unit"],
        image=product_dict.get("image"),
        category=product_dict["category"],
        sku=product_dict.get("sku"),
        active=product_dict["active"],
        created_at=product_dict["created_at"]
    )

@api_router.put("/products/{product_id}", response_model=ProductResponse)
async def update_product(product_id: str, product_update: ProductUpdate, admin: dict = Depends(require_admin)):
    if not ObjectId.is_valid(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID")
    
    update_data = {k: v for k, v in product_update.dict().items() if v is not None}
    
    if not update_data:
        raise HTTPException(status_code=400, detail="No update data provided")
    
    result = await db.products.update_one(
        {"_id": ObjectId(product_id)},
        {"$set": update_data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    
    product = await db.products.find_one({"_id": ObjectId(product_id)})
    
    return ProductResponse(
        id=str(product["_id"]),
        name=product["name"],
        description=product["description"],
        price=product["price"],
        unit=product["unit"],
        image=product.get("image"),
        category=product["category"],
        sku=product.get("sku"),
        active=product["active"],
        created_at=product["created_at"]
    )

@api_router.delete("/products/{product_id}")
async def delete_product(product_id: str, admin: dict = Depends(require_admin)):
    if not ObjectId.is_valid(product_id):
        raise HTTPException(status_code=400, detail="Invalid product ID")
    
    result = await db.products.update_one(
        {"_id": ObjectId(product_id)},
        {"$set": {"active": False}}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    
    return {"message": "Product deleted successfully"}

# ==================== CUSTOMER ENDPOINTS ====================

@api_router.get("/customers", response_model=List[CustomerResponse])
async def get_customers(current_user: dict = Depends(get_current_user)):
    query = {}
    if current_user["role"] == "sales":
        query["sales_person_id"] = str(current_user["_id"])
    
    customers = await db.customers.find(query).to_list(1000)
    return [
        CustomerResponse(
            id=str(c["_id"]),
            shop_name=c["shop_name"],
            mobile=c["mobile"],
            address=c["address"],
            sales_person_id=c["sales_person_id"],
            sales_person_name=c["sales_person_name"],
            created_at=c["created_at"]
        ) for c in customers
    ]

@api_router.post("/customers", response_model=CustomerResponse)
async def create_customer(customer: CustomerCreate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "sales":
        raise HTTPException(status_code=403, detail="Only sales team can add customers")
    
    customer_dict = {
        **customer.dict(),
        "sales_person_id": str(current_user["_id"]),
        "sales_person_name": current_user["name"],
        "created_at": datetime.utcnow()
    }
    
    result = await db.customers.insert_one(customer_dict)
    customer_dict["_id"] = result.inserted_id
    
    return CustomerResponse(
        id=str(customer_dict["_id"]),
        shop_name=customer_dict["shop_name"],
        mobile=customer_dict["mobile"],
        address=customer_dict["address"],
        sales_person_id=customer_dict["sales_person_id"],
        sales_person_name=customer_dict["sales_person_name"],
        created_at=customer_dict["created_at"]
    )

@api_router.get("/customers/{customer_id}", response_model=CustomerResponse)
async def get_customer(customer_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(customer_id):
        raise HTTPException(status_code=400, detail="Invalid customer ID")
    
    customer = await db.customers.find_one({"_id": ObjectId(customer_id)})
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    return CustomerResponse(
        id=str(customer["_id"]),
        shop_name=customer["shop_name"],
        mobile=customer["mobile"],
        address=customer["address"],
        sales_person_id=customer["sales_person_id"],
        sales_person_name=customer["sales_person_name"],
        created_at=customer["created_at"]
    )

# ==================== ORDER ENDPOINTS ====================

async def generate_order_number():
    # Generate order number: ORD-YYYYMMDD-XXXX
    today = datetime.utcnow()
    date_str = today.strftime("%Y%m%d")
    
    # Count orders today
    start_of_day = datetime(today.year, today.month, today.day)
    count = await db.orders.count_documents({"created_at": {"$gte": start_of_day}})
    
    return f"ORD-{date_str}-{count + 1:04d}"

@api_router.get("/orders", response_model=List[OrderResponse])
async def get_orders(
    salesman_id: Optional[str] = None,
    status: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    query = {}
    
    # Sales team can only see their own orders
    if current_user["role"] == "sales":
        query["sales_person_id"] = str(current_user["_id"])
    elif salesman_id:  # Admin can filter by salesman
        query["sales_person_id"] = salesman_id
    
    if status:
        query["status"] = status
    
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
        if end_date:
            date_query["$lte"] = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
        if date_query:
            query["created_at"] = date_query
    
    orders = await db.orders.find(query).sort("created_at", -1).to_list(1000)
    
    return [
        OrderResponse(
            id=str(o["_id"]),
            order_number=o["order_number"],
            customer_id=o["customer_id"],
            customer_details=o["customer_details"],
            sales_person_id=o["sales_person_id"],
            sales_person_name=o["sales_person_name"],
            items=[OrderItem(**item) for item in o["items"]],
            total_amount=o["total_amount"],
            status=o["status"],
            rejection_reason=o.get("rejection_reason"),
            created_at=o["created_at"],
            updated_at=o["updated_at"]
        ) for o in orders
    ]

@api_router.post("/orders", response_model=OrderResponse)
async def create_order(order: OrderCreate, current_user: dict = Depends(get_current_user)):
    if current_user["role"] != "sales":
        raise HTTPException(status_code=403, detail="Only sales team can create orders")
    
    # Validate customer
    if not ObjectId.is_valid(order.customer_id):
        raise HTTPException(status_code=400, detail="Invalid customer ID")
    
    customer = await db.customers.find_one({"_id": ObjectId(order.customer_id)})
    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")
    
    # Generate order number
    order_number = await generate_order_number()
    
    order_dict = {
        "order_number": order_number,
        "customer_id": str(customer["_id"]),
        "customer_details": {
            "shop_name": customer["shop_name"],
            "mobile": customer["mobile"],
            "address": customer["address"]
        },
        "sales_person_id": str(current_user["_id"]),
        "sales_person_name": current_user["name"],
        "items": [item.dict() for item in order.items],
        "total_amount": order.total_amount,
        "status": "pending",
        "created_at": datetime.utcnow(),
        "updated_at": datetime.utcnow()
    }
    
    result = await db.orders.insert_one(order_dict)
    order_dict["_id"] = result.inserted_id
    
    # Emit socket event to admin
    await sio.emit('new_order', {
        "order_id": str(order_dict["_id"]),
        "order_number": order_number,
        "sales_person_name": current_user["name"],
        "customer_name": customer["shop_name"],
        "total_amount": order.total_amount,
        "created_at": order_dict["created_at"].isoformat()
    })
    
    return OrderResponse(
        id=str(order_dict["_id"]),
        order_number=order_dict["order_number"],
        customer_id=order_dict["customer_id"],
        customer_details=order_dict["customer_details"],
        sales_person_id=order_dict["sales_person_id"],
        sales_person_name=order_dict["sales_person_name"],
        items=[OrderItem(**item) for item in order_dict["items"]],
        total_amount=order_dict["total_amount"],
        status=order_dict["status"],
        rejection_reason=order_dict.get("rejection_reason"),
        created_at=order_dict["created_at"],
        updated_at=order_dict["updated_at"]
    )

@api_router.get("/orders/{order_id}", response_model=OrderResponse)
async def get_order(order_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(order_id):
        raise HTTPException(status_code=400, detail="Invalid order ID")
    
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    # Sales team can only view their own orders
    if current_user["role"] == "sales" and order["sales_person_id"] != str(current_user["_id"]):
        raise HTTPException(status_code=403, detail="Access denied")
    
    return OrderResponse(
        id=str(order["_id"]),
        order_number=order["order_number"],
        customer_id=order["customer_id"],
        customer_details=order["customer_details"],
        sales_person_id=order["sales_person_id"],
        sales_person_name=order["sales_person_name"],
        items=[OrderItem(**item) for item in order["items"]],
        total_amount=order["total_amount"],
        status=order["status"],
        rejection_reason=order.get("rejection_reason"),
        created_at=order["created_at"],
        updated_at=order["updated_at"]
    )

@api_router.put("/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    status_update: OrderStatusUpdate,
    admin: dict = Depends(require_admin)
):
    if not ObjectId.is_valid(order_id):
        raise HTTPException(status_code=400, detail="Invalid order ID")
    
    if status_update.status not in ["approved", "rejected"]:
        raise HTTPException(status_code=400, detail="Invalid status")
    
    update_data = {
        "status": status_update.status,
        "updated_at": datetime.utcnow()
    }
    
    if status_update.status == "rejected" and status_update.rejection_reason:
        update_data["rejection_reason"] = status_update.rejection_reason
    
    result = await db.orders.update_one(
        {"_id": ObjectId(order_id)},
        {"$set": update_data}
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Order not found")
    
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    
    # Emit socket event to sales person
    await sio.emit('order_status_updated', {
        "order_id": str(order["_id"]),
        "order_number": order["order_number"],
        "status": status_update.status,
        "rejection_reason": status_update.rejection_reason
    })
    
    return {"message": "Order status updated successfully"}

# ==================== INVOICE PDF ENDPOINT ====================

@api_router.get("/orders/{order_id}/invoice")
async def get_invoice(order_id: str, admin: dict = Depends(require_admin)):
    if not ObjectId.is_valid(order_id):
        raise HTTPException(status_code=400, detail="Invalid order ID")
    
    order = await db.orders.find_one({"_id": ObjectId(order_id)})
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    
    # Create PDF
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    elements = []
    styles = getSampleStyleSheet()
    
    # Title
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=24,
        textColor=colors.HexColor('#1a73e8'),
        spaceAfter=30,
        alignment=TA_CENTER
    )
    elements.append(Paragraph("VEDWELL", title_style))
    elements.append(Paragraph("Sales Order Invoice", styles['Heading2']))
    elements.append(Spacer(1, 0.3*inch))
    
    # Order details
    order_info = [
        ["Order Number:", order["order_number"]],
        ["Date:", order["created_at"].strftime("%Y-%m-%d %H:%M")],
        ["Status:", order["status"].upper()],
        ["Salesperson:", order["sales_person_name"]]
    ]
    
    order_table = Table(order_info, colWidths=[2*inch, 4*inch])
    order_table.setStyle(TableStyle([
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(order_table)
    elements.append(Spacer(1, 0.3*inch))
    
    # Customer details
    elements.append(Paragraph("Customer Information", styles['Heading3']))
    customer_info = [
        ["Shop Name:", order["customer_details"]["shop_name"]],
        ["Mobile:", order["customer_details"]["mobile"]],
        ["Address:", order["customer_details"]["address"]]
    ]
    
    customer_table = Table(customer_info, colWidths=[2*inch, 4*inch])
    customer_table.setStyle(TableStyle([
        ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 10),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(customer_table)
    elements.append(Spacer(1, 0.3*inch))
    
    # Items table
    elements.append(Paragraph("Order Items", styles['Heading3']))
    items_data = [["Product", "Quantity", "Unit", "Price", "Subtotal"]]
    
    for item in order["items"]:
        items_data.append([
            item["product_name"],
            str(item["quantity"]),
            item["unit"],
            f"₹{item['price']:.2f}",
            f"₹{item['subtotal']:.2f}"
        ])
    
    items_data.append(["", "", "", "Total:", f"₹{order['total_amount']:.2f}"])
    
    items_table = Table(items_data, colWidths=[2.5*inch, 1*inch, 0.8*inch, 1*inch, 1*inch])
    items_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 12),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -2), colors.beige),
        ('GRID', (0, 0), (-1, -2), 1, colors.black),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, -1), (-1, -1), 12),
        ('BACKGROUND', (0, -1), (-1, -1), colors.lightgrey),
    ]))
    elements.append(items_table)
    
    # Build PDF
    doc.build(elements)
    buffer.seek(0)
    
    return Response(
        content=buffer.getvalue(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=invoice_{order['order_number']}.pdf"
        }
    )

# ==================== EXCEL EXPORT ENDPOINT ====================

@api_router.get("/orders/export/excel")
async def export_orders_excel(
    salesman_id: Optional[str] = None,
    status: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    admin: dict = Depends(require_admin)
):
    query = {}
    
    if salesman_id:
        query["sales_person_id"] = salesman_id
    
    if status:
        query["status"] = status
    
    if start_date or end_date:
        date_query = {}
        if start_date:
            date_query["$gte"] = datetime.fromisoformat(start_date.replace('Z', '+00:00'))
        if end_date:
            date_query["$lte"] = datetime.fromisoformat(end_date.replace('Z', '+00:00'))
        if date_query:
            query["created_at"] = date_query
    
    orders = await db.orders.find(query).sort("created_at", -1).to_list(1000)
    
    # Create Excel workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders"
    
    # Headers
    headers = ["Order Number", "Date", "Salesperson", "Customer", "Mobile", "Total Amount", "Status"]
    ws.append(headers)
    
    # Style headers
    header_fill = PatternFill(start_color="1a73e8", end_color="1a73e8", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")
    
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    
    # Add data
    for order in orders:
        ws.append([
            order["order_number"],
            order["created_at"].strftime("%Y-%m-%d %H:%M"),
            order["sales_person_name"],
            order["customer_details"]["shop_name"],
            order["customer_details"]["mobile"],
            order["total_amount"],
            order["status"].upper()
        ])
    
    # Adjust column widths
    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(cell.value)
            except:
                pass
        adjusted_width = min(max_length + 2, 50)
        ws.column_dimensions[column_letter].width = adjusted_width
    
    # Save to buffer
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    
    return Response(
        content=buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": "attachment; filename=orders_export.xlsx"
        }
    )

# ==================== SEED DATA ENDPOINT ====================

@api_router.post("/seed-data")
async def seed_data():
    """Seed initial data for testing"""
    
    # Check if already seeded
    existing_products = await db.products.count_documents({})
    if existing_products > 0:
        return {"message": "Data already seeded"}
    
    # Sample products
    products = [
        {
            "name": "Vedwell Ashwagandha Capsules",
            "description": "Premium quality Ashwagandha capsules for stress relief and vitality",
            "price": 499.0,
            "unit": "boxes",
            "category": "Ayurvedic Supplements",
            "active": True,
            "created_at": datetime.utcnow()
        },
        {
            "name": "Vedwell Turmeric Powder",
            "description": "Pure turmeric powder with high curcumin content",
            "price": 299.0,
            "unit": "boxes",
            "category": "Spices & Herbs",
            "active": True,
            "created_at": datetime.utcnow()
        },
        {
            "name": "Vedwell Triphala Churna",
            "description": "Traditional Ayurvedic digestive supplement",
            "price": 199.0,
            "unit": "boxes",
            "category": "Ayurvedic Supplements",
            "active": True,
            "created_at": datetime.utcnow()
        },
        {
            "name": "Vedwell Chyawanprash",
            "description": "Immunity boosting Ayurvedic jam",
            "price": 399.0,
            "unit": "boxes",
            "category": "Immunity Boosters",
            "active": True,
            "created_at": datetime.utcnow()
        },
        {
            "name": "Vedwell Herbal Tea",
            "description": "Refreshing herbal tea blend",
            "price": 249.0,
            "unit": "boxes",
            "category": "Beverages",
            "active": True,
            "created_at": datetime.utcnow()
        }
    ]
    
    await db.products.insert_many(products)
    
    # Create admin user
    admin_exists = await db.users.find_one({"email": "admin@vedwell.com"})
    if not admin_exists:
        admin_user = {
            "email": "admin@vedwell.com",
            "password": hash_password("admin123"),
            "name": "Admin User",
            "role": "admin",
            "created_at": datetime.utcnow()
        }
        await db.users.insert_one(admin_user)
    
    # Create sample sales user
    sales_exists = await db.users.find_one({"email": "sales@vedwell.com"})
    if not sales_exists:
        sales_user = {
            "email": "sales@vedwell.com",
            "password": hash_password("sales123"),
            "name": "Sales Person",
            "role": "sales",
            "created_at": datetime.utcnow()
        }
        await db.users.insert_one(sales_user)
    
    return {
        "message": "Data seeded successfully",
        "admin_credentials": {"email": "admin@vedwell.com", "password": "admin123"},
        "sales_credentials": {"email": "sales@vedwell.com", "password": "sales123"}
    }

# ==================== SOCKETIO EVENTS ====================

@sio.event
async def connect(sid, environ):
    logger.info(f"Client connected: {sid}")

@sio.event
async def disconnect(sid):
    logger.info(f"Client disconnected: {sid}")

# ==================== HEALTH CHECK ====================

@api_router.get("/health")
async def health_check():
    return {"status": "healthy"}

# ==================== INCLUDE ROUTER ====================

app.include_router(api_router)

# ==================== TRACKING MODULE (ADD-ON) ====================
# Import and include tracking routes - this is an add-on module
from tracking import create_tracking_routes
tracking_router = create_tracking_routes(db, get_current_user, require_admin, sio)
app.include_router(tracking_router)

# ==================== ADMIN PANEL ROUTES ====================

# Serve admin panel - must be after API router but before middleware
admin_dist_path = Path(__file__).parent.parent / "admin" / "dist"
if admin_dist_path.exists():
    # Mount static assets FIRST
    app.mount("/admin/assets", StaticFiles(directory=str(admin_dist_path / "assets")), name="admin-assets")
    
    logger.info(f"Admin panel available at /admin from {admin_dist_path}")

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount Socket.IO
app.mount("/socket.io", socket_io_app)

# Admin panel HTML routes - after CORS middleware and Socket.IO
if admin_dist_path.exists():
    @app.get("/admin/{full_path:path}")
    async def serve_admin_path(full_path: str):
        # Don't serve for /admin/assets (already handled by mount)
        if full_path.startswith("assets/"):
            raise HTTPException(status_code=404)
        index_file = admin_dist_path / "index.html"
        return FileResponse(index_file)
    
    @app.get("/admin")
    @app.get("/admin/")
    async def serve_admin_root():
        index_file = admin_dist_path / "index.html"
        return FileResponse(index_file)

# Root health check for Kubernetes liveness probe
@app.get("/")
async def root_health():
    return {"status": "healthy", "app": "vedwell"}

# Health check endpoint
@app.get("/health")
async def health():
    return {"status": "healthy"}

@app.get("/api/health")
async def api_health():
    return {"status": "healthy"}

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()

