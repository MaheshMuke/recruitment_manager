from enum import Enum
import os
from typing import Any

from bson import ObjectId
from fastapi import FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorCollection
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from pymongo.errors import PyMongoError
from dotenv import load_dotenv

load_dotenv()

MONGO_URI = os.getenv("MONGO_URI")

DATABASE_NAME = os.getenv("DATABASE_NAME")
COLLECTION_NAME = os.getenv("COLLECTION_NAME")


class CandidateStatus(str, Enum):
    applied = "applied"
    interview = "interview"
    selected = "selected"
    rejected = "rejected"


class CandidateCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    email: EmailStr
    skill: str = Field(..., min_length=1, max_length=100)
    status: CandidateStatus


class CandidateStatusUpdate(BaseModel):
    status: CandidateStatus


class CandidateResponse(BaseModel):
    id: str
    name: str
    email: EmailStr
    skill: str
    status: CandidateStatus


class ErrorResponse(BaseModel):
    detail: str


class HealthResponse(BaseModel):
    status: str


app = FastAPI(
    title="Candidate Management API",
    version="1.0.0",
    description="Production-ready FastAPI backend for candidate management using MongoDB Atlas.",
)


class MongoState(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: AsyncIOMotorClient | None = None
    collection: AsyncIOMotorCollection | None = None


mongo_state = MongoState()


def serialize_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Convert MongoDB document to API-safe response format."""
    return {
        "id": str(candidate["_id"]),
        "name": candidate["name"],
        "email": candidate["email"],
        "skill": candidate["skill"],
        "status": candidate["status"],
    }


def get_collection() -> AsyncIOMotorCollection:
    if mongo_state.collection is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database is not initialized",
        )
    return mongo_state.collection


def parse_object_id(candidate_id: str) -> ObjectId:
    if not ObjectId.is_valid(candidate_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid candidate id format",
        )
    return ObjectId(candidate_id)


@app.on_event("startup")
async def startup_event() -> None:
    try:
        mongo_state.client = AsyncIOMotorClient(MONGO_URI, serverSelectionTimeoutMS=5000)
        await mongo_state.client.admin.command("ping")

        database = mongo_state.client[DATABASE_NAME]
        mongo_state.collection = database[COLLECTION_NAME]

        # Ensure unique emails for candidate records.
        await mongo_state.collection.create_index("email", unique=True)
    except PyMongoError as exc:
        raise RuntimeError(f"Failed to connect to MongoDB Atlas: {exc}") from exc


@app.on_event("shutdown")
async def shutdown_event() -> None:
    if mongo_state.client is not None:
        mongo_state.client.close()


@app.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(status="ok")


@app.get("/")
async def root(request: Request) -> dict[str, str]:
    base_url = str(request.base_url).rstrip("/")

    return {
        "message": "Candidate Management API is running",
        "swagger_ui": f"{base_url}/docs",
        "redoc_ui": f"{base_url}/redoc",
        "health": f"{base_url}/health",
        "create_candidate": f"{base_url}/candidates",
        "get_all_candidates": f"{base_url}/candidates",
        "filter_candidates_by_status": f"{base_url}/candidates?status=applied",
        "update_candidate_status": f"{base_url}/candidates/{{candidate_id}}/status",
        "create_candidate_ui": f"{base_url}/docs#/default/create_candidate_candidates_post",
        "get_all_candidates_ui": f"{base_url}/docs#/default/get_all_candidates_candidates_get",
        "update_candidate_status_ui": f"{base_url}/docs#/default/update_candidate_status_candidates__candidate_id__status_put",
    }


@app.post(
    "/candidates",
    response_model=CandidateResponse,
    status_code=status.HTTP_201_CREATED,
    responses={400: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def create_candidate(payload: CandidateCreate) -> CandidateResponse:
    collection = get_collection()

    document = payload.model_dump()
    try:
        result = await collection.insert_one(document)
        created_candidate = await collection.find_one({"_id": result.inserted_id})
    except PyMongoError as exc:
        error_text = str(exc).lower()
        if "duplicate key" in error_text:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Candidate with this email already exists",
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database operation failed",
        ) from exc

    if created_candidate is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to retrieve created candidate",
        )

    return CandidateResponse(**serialize_candidate(created_candidate))


@app.get(
    "/candidates",
    response_model=list[CandidateResponse],
    responses={503: {"model": ErrorResponse}},
)
async def get_all_candidates(status_filter: CandidateStatus | None = Query(default=None, alias="status")) -> list[CandidateResponse]:
    collection = get_collection()

    query: dict[str, Any] = {}
    if status_filter is not None:
        query["status"] = status_filter.value

    try:
        candidates_cursor = collection.find(query)
        candidates = await candidates_cursor.to_list(length=None)
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database operation failed",
        ) from exc

    return [CandidateResponse(**serialize_candidate(candidate)) for candidate in candidates]


@app.put(
    "/candidates/{candidate_id}/status",
    response_model=CandidateResponse,
    responses={400: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def update_candidate_status(candidate_id: str, payload: CandidateStatusUpdate) -> CandidateResponse:
    collection = get_collection()
    object_id = parse_object_id(candidate_id)

    try:
        update_result = await collection.update_one(
            {"_id": object_id},
            {"$set": {"status": payload.status.value}},
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database operation failed",
        ) from exc

    if update_result.matched_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Candidate not found",
        )

    try:
        updated_candidate = await collection.find_one({"_id": object_id})
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database operation failed",
        ) from exc

    if updated_candidate is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Candidate not found",
        )

    return CandidateResponse(**serialize_candidate(updated_candidate))


@app.exception_handler(HTTPException)
async def http_exception_handler(_, exc: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
