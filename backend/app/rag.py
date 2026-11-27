import hashlib
import json
import math
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models import Listing, ListingEmbedding, Variant


def listing_document(listing: Listing) -> str:
    vehicle = listing.variant.vehicle
    variant = listing.variant
    details = [
        f"{vehicle.model_year} {vehicle.make} {vehicle.model}",
        f"Body style: {vehicle.body_style or 'not specified'}",
        f"Fuel type: {variant.fuel_type or 'not specified'}",
        f"Transmission: {variant.transmission or 'not specified'}",
        f"Condition: {listing.condition}",
        f"Price: {listing.price} {listing.currency_code}",
        f"Seats: {variant.seating_capacity or 'not specified'}",
        f"Mileage or range: {variant.mileage_rating or 'not specified'} {variant.mileage_rating_unit or ''}",
        f"Location: {listing.city or 'not specified'}, India",
        f"Safety rating: {vehicle.safety_rating or 'not specified'} out of 5",
        f"Catalog note: {vehicle.description or 'No description provided'}",
    ]
    return "\n".join(details)


def embedding_model(provider: str) -> str:
    if provider == "ollama":
        return os.getenv("OLLAMA_EMBEDDING_MODEL", "nomic-embed-text")
    return os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")


def embed_texts(texts: list[str], provider: str, model: str) -> list[list[float]]:
    if not texts:
        return []

    if provider == "ollama":
        base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1").rstrip("/")
        if base_url.endswith("/v1"):
            base_url = base_url[:-3]
        request = Request(
            f"{base_url}/api/embed",
            data=json.dumps({"model": model, "input": texts}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=120) as response:
                result = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError) as error:
            raise RuntimeError(f"Could not create Ollama embeddings with {model}: {error}") from error
        vectors = result.get("embeddings", [])
    else:
        from openai import OpenAI

        response = OpenAI(api_key=os.getenv("OPENAI_API_KEY")).embeddings.create(model=model, input=texts)
        vectors = [item.embedding for item in sorted(response.data, key=lambda item: item.index)]

    if len(vectors) != len(texts) or any(not vector for vector in vectors):
        raise RuntimeError("The embedding service returned an unexpected response")
    return vectors


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        return 0.0
    left_length = math.sqrt(sum(value * value for value in left))
    right_length = math.sqrt(sum(value * value for value in right))
    if not left_length or not right_length:
        return 0.0
    return sum(a * b for a, b in zip(left, right)) / (left_length * right_length)


def retrieve_relevant_cars(
    db: Session,
    query: str,
    candidate_ids: list[int],
    country_code: str,
    provider: str,
    limit: int = 4,
) -> list[dict]:
    if not candidate_ids:
        return []

    model = embedding_model(provider)
    listings = list(db.scalars(
        select(Listing)
        .join(Listing.variant)
        .join(Variant.vehicle)
        .options(joinedload(Listing.variant).joinedload(Variant.vehicle))
        .where(
            Listing.country_code == country_code.upper(),
            Listing.is_active.is_(True),
            Listing.id.in_(candidate_ids),
        )
    ).unique())
    if not listings:
        return []

    documents = {listing.id: listing_document(listing) for listing in listings}
    hashes = {
        listing_id: hashlib.sha256(document.encode("utf-8")).hexdigest()
        for listing_id, document in documents.items()
    }
    stored = {
        row.listing_id: row
        for row in db.scalars(select(ListingEmbedding).where(ListingEmbedding.listing_id.in_(documents)))
    }
    stale_ids = [
        listing_id for listing_id, content_hash in hashes.items()
        if listing_id not in stored
        or stored[listing_id].content_hash != content_hash
        or stored[listing_id].model_name != f"{provider}:{model}"
    ]
    pending_texts = [documents[listing_id] for listing_id in stale_ids] + [query]
    vectors = embed_texts(pending_texts, provider, model)
    listing_vectors = {
        listing_id: vectors[index]
        for index, listing_id in enumerate(stale_ids)
    }

    for index, listing_id in enumerate(stale_ids):
        row = stored.get(listing_id)
        if row is None:
            row = ListingEmbedding(listing_id=listing_id)
            db.add(row)
        row.content_hash = hashes[listing_id]
        row.model_name = f"{provider}:{model}"
        row.embedding_json = json.dumps(listing_vectors[listing_id])

    query_vector = vectors[-1]
    if stale_ids:
        db.commit()
    matches = []
    for listing_id, document in documents.items():
        vector = listing_vectors.get(listing_id)
        if vector is None:
            vector = json.loads(stored[listing_id].embedding_json)
        matches.append({
            "listing_id": listing_id,
            "similarity": round(cosine_similarity(query_vector, vector), 4),
            "document": document,
        })
    return sorted(matches, key=lambda item: (-item["similarity"], item["listing_id"]))[:limit]
