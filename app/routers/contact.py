import logging

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.contact import ContactMessage
from app.schemas.contact import ContactCreate, ContactCreateResponse, ContactRead
from app.services.auto_tasks import sync_contact_message
from app.services.public_ratelimit import public_form_limit

logger = logging.getLogger("bidii.contact")

router = APIRouter(prefix="/api/contact", tags=["contact"])


@router.post("", response_model=ContactCreateResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(public_form_limit("contact", 20))])
def submit_contact_message(payload: ContactCreate, db: Session = Depends(get_db)) -> ContactCreateResponse:
    """
    Receives a contact form submission from the frontend's Contact page,
    persists it, and returns a confirmation. This is the endpoint
    src/pages/Contact.tsx's onSubmit calls.
    """
    record = ContactMessage(
        name=payload.name,
        email=payload.email,
        phone=payload.phone,
        subject=payload.subject,
        message=payload.message,
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    logger.info("New contact message from %s <%s> (subject=%s)", record.name, record.email, record.subject.value)
    sync_contact_message(db, record)  # a "Reply to ..." task for the people who handle messages; never raises

    return ContactCreateResponse(data=ContactRead.model_validate(record))
