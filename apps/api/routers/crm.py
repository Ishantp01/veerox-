from __future__ import annotations

import csv
import io
from uuid import UUID

import openpyxl
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from apps.api.core.phone import normalize_phone
from apps.api.core.tools import get_or_create_lead_for_user
from apps.api.core.user_lookup import find_user_by_phone
from apps.api.db.models import Contact, Lead, LeadStatusPreset, Org, User
from apps.api.deps import (
    DbDep,
    RequestAccountUserDep,
    MemberScopeDep,
    RequestOrgDep,
    require_feature,
    verify_admin_or_session,
)
from apps.api.routers.admin import (
    _E164_PATTERN,
    _csv_streaming_response,
    add_sample_instructions_sheet,
    _iter_csv_rows,
    _iter_xlsx_rows,
)
from apps.api.schemas.lead import LeadOut
from apps.api.schemas.crm import (
    ContactCreate,
    ContactImportError,
    ContactImportResult,
    ContactOut,
    ContactUpdateIn,
    ContactWithLeadsOut,
)

async def _org_country_code(db, org_id: UUID) -> str | None:
    org_row = await db.get(Org, org_id)
    return org_row.default_country_code if org_row else None


router = APIRouter(
    prefix="/crm",
    tags=["crm"],
    dependencies=[Depends(verify_admin_or_session), Depends(require_feature("crm"))],
)

_CONTACT_SAMPLE_ROWS = [
    {"name": "Asha Verma", "phone": "9876543210", "email": "asha@example.com", "company": "Acme Inc."},
    {"name": "Rohit Singh", "phone": "9876543211", "email": "", "company": ""},
]


@router.get("/contacts", response_model=list[ContactOut])
async def list_contacts(
    db: DbDep,
    org_id: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    q: str | None = Query(None, description="Filter by name/phone substring"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[Contact]:
    """Siloed by creator — every caller, admin included, only ever sees
    contacts they personally created (see db/models/contact.py)."""
    stmt = (
        select(Contact)
        .where(Contact.org_id == org_id, Contact.created_by_account_user_id == account_user_id)
        .order_by(Contact.created_at.desc())
    )
    if q:
        like = f"%{q}%"
        stmt = stmt.where((Contact.name.ilike(like)) | (Contact.phone.ilike(like)))
    stmt = stmt.limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.post("/contacts", response_model=ContactOut, status_code=201)
async def create_contact(
    payload: ContactCreate, db: DbDep, org_id: RequestOrgDep, account_user_id: RequestAccountUserDep
) -> Contact:
    contact = Contact(
        org_id=org_id,
        name=payload.name,
        phone=normalize_phone(payload.phone, await _org_country_code(db, org_id)),
        email=payload.email,
        company=payload.company,
        tags=payload.tags,
        owner_user_id=payload.owner_user_id,
        created_by_account_user_id=account_user_id,
    )
    db.add(contact)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="You already have a contact with that phone number")
    await db.refresh(contact)
    return contact


# Status a Lead gets when it is created from a Contact (Leads page "New
# Contact"). A custom pipeline stage — auto-added to the org's
# LeadStatusPreset list the first time it's needed.
CONTACT_LEAD_STATUS = "Contact"


@router.post("/contacts/{contact_id}/lead", response_model=LeadOut)
async def create_lead_from_contact(
    contact_id: UUID,
    db: DbDep,
    org_id: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    member_scope: MemberScopeDep,
) -> Lead:
    """Bring a Contact onto the Leads page: create a Lead linked to it with
    status "Contact". Idempotent — a contact that already has a lead returns
    that lead untouched."""
    contact = (
        await db.execute(
            select(Contact).where(
                Contact.id == contact_id,
                Contact.org_id == org_id,
                Contact.created_by_account_user_id == account_user_id,
            )
        )
    ).scalar_one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact not found")

    # Leads hang off the messaging User (one per org+phone), not the Contact.
    user = await find_user_by_phone(db, org_id, contact.phone)
    if user is None:
        user = User(org_id=org_id, phone=contact.phone, name=contact.name)
        db.add(user)
        await db.flush()

    # get_or_create_lead_for_user dedupes on (org_id, user_id) now (one Lead
    # per user, ever — see migrations/versions/b4c5d6e7f8a9), not on
    # contact_id like this endpoint used to. If this user already has a
    # lead linked to a contact (this one or a prior one), leave it alone —
    # same idempotent "untouched" contract as before.
    lead = await get_or_create_lead_for_user(
        db, org_id, user.id, name=contact.name, phone=contact.phone, intent="contact"
    )
    if lead.contact_id is not None:
        await db.commit()
        await db.refresh(lead)
        return lead

    has_preset = (
        await db.execute(
            select(LeadStatusPreset.id).where(
                LeadStatusPreset.org_id == org_id, LeadStatusPreset.name == CONTACT_LEAD_STATUS
            )
        )
    ).first()
    if has_preset is None:
        db.add(LeadStatusPreset(org_id=org_id, name=CONTACT_LEAD_STATUS))

    lead.contact_id = contact.id
    lead.status = CONTACT_LEAD_STATUS
    lead.tags = contact.tags
    # A member only sees leads they own, so they'd lose sight of the one
    # they just created otherwise. Preserve an existing claim.
    if member_scope and lead.claimed_by_account_user_id is None:
        lead.claimed_by_account_user_id = member_scope
        lead.claimed_at = func.now()
    await db.commit()
    await db.refresh(lead)
    return lead


@router.get("/contacts/sample.csv")
async def sample_contacts_csv() -> StreamingResponse:
    """Blank-data template for POST /contacts/import. Registered ahead of
    GET /contacts/{contact_id} so its literal path isn't swallowed by that
    route's UUID path param."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["name", "phone", "email", "company"])
    for row in _CONTACT_SAMPLE_ROWS:
        writer.writerow([row["name"], row["phone"], row["email"], row["company"]])
    buf.seek(0)
    return _csv_streaming_response(buf.getvalue(), "contacts-sample.csv")


@router.get("/contacts/sample.xlsx")
async def sample_contacts_xlsx() -> StreamingResponse:
    """Same template as GET /contacts/sample.csv, as an .xlsx workbook."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Contacts"
    sheet.append(["name", "phone", "email", "company"])
    for row in _CONTACT_SAMPLE_ROWS:
        sheet.append([row["name"], row["phone"], row["email"], row["company"]])
    for cell in sheet["B"][1:]:
        cell.number_format = "@"
    add_sample_instructions_sheet(workbook)

    buf = io.BytesIO()
    workbook.save(buf)
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="contacts-sample.xlsx"'},
    )


@router.post("/contacts/import", response_model=ContactImportResult)
async def import_contacts_file(
    db: DbDep,
    org_id: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    file: UploadFile = File(...),
) -> ContactImportResult:
    """Bulk-import contacts from an uploaded CSV or Excel (.xlsx) file. Only
    'phone' is required (name/email/company are optional columns). A row
    whose phone matches a contact the importer already owns updates that
    contact's other fields instead of erroring on the (org_id, phone,
    created_by_account_user_id) unique constraint — reimporting the same
    list is a safe way to refresh your own contacts. A phone already used by
    a contact someone ELSE in the org created is unaffected by that row —
    each team member's contact list is independent (see db/models/
    contact.py's docstring), so it's simply added as your own new contact,
    same as a phone nobody has yet.
    Registered ahead of GET /contacts/{contact_id} so its literal path isn't
    swallowed by that route's UUID path param.
    """
    filename = (file.filename or "").lower()
    raw = await file.read()
    if filename.endswith(".csv"):
        rows = list(_iter_csv_rows(raw))
    elif filename.endswith(".xlsx"):
        rows = list(_iter_xlsx_rows(raw))
    else:
        raise HTTPException(status_code=400, detail="Only .csv or .xlsx files are supported")

    own_result = await db.execute(
        select(Contact).where(
            Contact.org_id == org_id, Contact.created_by_account_user_id == account_user_id
        )
    )
    existing_by_phone = {c.phone: c for c in own_result.scalars().all()}
    country_code = await _org_country_code(db, org_id)

    imported = 0
    updated = 0
    errors: list[ContactImportError] = []
    for row_num, row in rows:
        phone = row.get("phone", "")
        if not phone:
            errors.append(ContactImportError(row=row_num, reason="missing phone"))
            continue
        normalized = normalize_phone(phone, country_code)
        if not _E164_PATTERN.match(normalized):
            errors.append(
                ContactImportError(
                    row=row_num,
                    reason=(
                        f"phone '{phone}' is not a valid phone number "
                        f"(numbers without a country code get {country_code or '+91'} added)"
                    ),
                )
            )
            continue

        name = row.get("name") or None
        email = row.get("email") or None
        company = row.get("company") or None
        tags = [t.strip() for t in row.get("tags", "").split(",") if t.strip()] or None

        existing = existing_by_phone.get(normalized)
        if existing is not None:
            if name:
                existing.name = name
            if email:
                existing.email = email
            if company:
                existing.company = company
            if tags:
                existing.tags = tags
            updated += 1
        else:
            contact = Contact(
                org_id=org_id,
                name=name,
                phone=normalized,
                email=email,
                company=company,
                tags=tags,
                created_by_account_user_id=account_user_id,
            )
            db.add(contact)
            existing_by_phone[normalized] = contact
            imported += 1

    await db.commit()
    return ContactImportResult(imported=imported, updated=updated, skipped=len(errors), errors=errors)


@router.get("/contacts/{contact_id}", response_model=ContactWithLeadsOut)
async def get_contact(
    contact_id: UUID, db: DbDep, org_id: RequestOrgDep, account_user_id: RequestAccountUserDep
) -> Contact:
    stmt = (
        select(Contact)
        .where(
            Contact.id == contact_id,
            Contact.org_id == org_id,
            Contact.created_by_account_user_id == account_user_id,
        )
        .options(selectinload(Contact.leads))
    )
    result = await db.execute(stmt)
    contact = result.scalar_one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    return contact


@router.patch("/contacts/{contact_id}", response_model=ContactOut)
async def update_contact(
    contact_id: UUID,
    payload: ContactUpdateIn,
    db: DbDep,
    org_id: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
) -> Contact:
    stmt = select(Contact).where(
        Contact.id == contact_id,
        Contact.org_id == org_id,
        Contact.created_by_account_user_id == account_user_id,
    )
    contact = (await db.execute(stmt)).scalar_one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    fields = payload.model_dump(exclude_unset=True)
    if "phone" in fields and not fields["phone"]:
        raise HTTPException(status_code=400, detail="Phone cannot be empty")
    if fields.get("phone"):
        fields["phone"] = normalize_phone(fields["phone"], await _org_country_code(db, org_id))
    for field, value in fields.items():
        setattr(contact, field, value)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="You already have a contact with that phone number")
    await db.refresh(contact)
    return contact


@router.delete("/contacts/{contact_id}")
async def delete_contact(
    contact_id: UUID, db: DbDep, org_id: RequestOrgDep, account_user_id: RequestAccountUserDep
) -> dict[str, bool]:
    """Delete a contact. Leads/appointments that reference it (``ondelete="SET NULL"``
    on their ``contact_id`` FK) are kept — they just lose the contact link, not deleted."""
    stmt = select(Contact).where(
        Contact.id == contact_id,
        Contact.org_id == org_id,
        Contact.created_by_account_user_id == account_user_id,
    )
    contact = (await db.execute(stmt)).scalar_one_or_none()
    if contact is None:
        raise HTTPException(status_code=404, detail="Contact not found")
    await db.delete(contact)
    await db.commit()
    return {"ok": True}
