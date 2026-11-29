"""
Backend Server for CareerMatch AI.
FastAPI Application providing REST APIs with strict owner-based data isolation:
- Existing Core Features:
  1. AI-powered resume parsing (PDF via PyMuPDF + pypdf, DOCX via python-docx, TXT)
  2. Student skill assessment & semantic skill-gap analysis
  3. Personalized Google Gemini AI career recommendations & courses (Free & Paid)
  4. Interactive roadmap node graph generation
  5. Resume improvement suggestions
  6. Relational Database Student Dashboard & analysis history
- CareerMatch AI Advanced Modules:
  - JWT Authentication & Central Student Career Profile (`/api/auth/*`, `/api/profile`)
  - Module 1: Live Job Market Intelligence (`/api/jobs/market`)
  - Module 2: AI Mock Interview Simulator (`/api/interview/*`)
  - Module 3: ATS Resume Simulator (`/api/ats/evaluate`)
  - Module 4: GitHub Skill Verification & Portfolio Analyzer (`/api/github/analyze`)
  - Module 5: Adaptive AI Learning Roadmap (`/api/roadmap/adaptive`, `/api/roadmap/task`, `/api/roadmap/quiz`)
  - Module 6: AI Skill Assessment Lab (`/api/assessment/*`)
  - Module 7: Career Path & Salary Intelligence (`/api/career/compare`)
  - Module 8: Placement Readiness Index (`/api/readiness/index`)
"""

import base64
import hashlib
import hmac
import json
import logging
import time
import mimetypes
import os
import re
import subprocess
import traceback
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile  # type: ignore
from fastapi.middleware.cors import CORSMiddleware  # type: ignore
from fastapi.responses import FileResponse, JSONResponse  # type: ignore
from fastapi.staticfiles import StaticFiles  # type: ignore
from starlette.concurrency import run_in_threadpool

from backend.ai_service import (
    extract_structured_resume_with_gemini,
    generate_career_intelligence,
    get_skill_learning_resources,
    is_configured as is_ai_configured,
)
from backend.career_modules import (
    DEFAULT_PRI_WEIGHTS,
    analyze_github_portfolio,
    compare_career_paths,
    compute_placement_readiness_index,
    decode_jwt_token,
    evaluate_ats_resume,
    fetch_job_market_intelligence,
    generate_skill_assessment,
    get_adaptive_roadmap,
    get_assessment_hint,
    get_assessment_history,
    get_interview_history,
    get_student_profile,
    import_student_profile,
    login_demo_user,
    login_user,
    register_user,
    start_interview_session,
    submit_interview_answer,
    submit_roadmap_stage_quiz,
    submit_skill_assessment,
    toggle_learning_task,
    update_student_profile,
    verify_session_token,
)
from backend.config import (
    APP_ENV,
    CORS_ORIGINS,
    GUEST_DATA_TTL_DAYS,
    HEALTH_KEY,
    JWT_SECRET,
    PORT as DEFAULT_PORT,
    ROOT_DIR,
)
from backend.database import (
    check_and_increment_ai_usage,
    claim_guest_data,
    delete_analysis_record,
    delete_owner_records,
    export_owner_records,
    get_ai_usage,
    get_analysis_by_id,
    get_connection,
    get_dashboard_metrics,
    get_resume_by_id,
    get_roadmap_progress,
    init_db,
    save_analysis_record,
    save_resume,
    save_roadmap_progress,
    update_resume_skills,
)
from backend.matching_engine import (
    DEFAULT_WEIGHTS,
    ROLE_TEMPLATES,
    SAMPLE_RESUMES,
    build_roadmap_tree_nodes,
    build_skill_gaps,
    match_resume_to_job,
    resolve_job_profile,
)
from backend.rate_limiter import rate_limiter
from backend.resume_parser import (
    extract_text_from_file_bytes,
    parse_resume_text_to_profile,
    sanitize_plain_text,
    sanitize_short_field,
)
from backend.resume_builder_service import (
    FICTIONAL_TEST_PROFILES,
    TEMPLATES_METADATA,
    ResumeDocxGenerator,
    ResumePdfGenerator,
    get_template_by_id,
    validate_resume_profile,
)
from backend.roles_catalog import get_roles_by_category, get_roles_catalog

logger = logging.getLogger(__name__)

FRONTEND_DIR = os.path.join(ROOT_DIR, "frontend")


def seed_initial_sqlite_data() -> None:
    """Initialize relational tables without deleting user data at application startup.

    Legacy demo-account cleanup must be an explicit, reviewed maintenance task.
    Running broad DELETE statements on every production boot can remove real
    accounts and resumes that happen to match demo-like email or filename patterns.
    """
    init_db()


# Initialize database on module load with graceful error handling
try:
    seed_initial_sqlite_data()
except Exception as exc:
    logger.warning("Initial database seeding warning (will retry on first request): %s", exc)


# ============================================================================
# SECURITY & OWNERSHIP HELPERS
# ============================================================================

def _sign_cookie_val(val: str) -> str:
    sig = hmac.new(JWT_SECRET.encode("utf-8"), val.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{val}.{sig}"


def _verify_cookie_val(raw: Optional[str]) -> Optional[str]:
    if not raw or "." not in raw:
        return None
    val, sig = raw.rsplit(".", 1)
    expected_sig = hmac.new(JWT_SECRET.encode("utf-8"), val.encode("utf-8"), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig, expected_sig):
        return val
    return None


async def get_owner(request: Request) -> Tuple[str, bool]:
    """
    FastAPI dependency returning (owner_id, is_authenticated).
    - Authenticated: verified from Neon Managed Better Auth session or signed JWT
    - Guest: verified signed cm_sid cookie or newly generated guest session
    Never trusts client-supplied user ID in queries, headers, or body.
    """
    # 1. Check verified session / token from Authorization header or cookies
    auth_header = request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.strip():
        raw = auth_header.strip()
        if raw.lower().startswith("bearer "):
            token = raw[7:].strip()
        else:
            token = raw
    elif request.cookies.get("better-auth.session_token"):
        token = request.cookies.get("better-auth.session_token")
    elif request.cookies.get("cm_jwt_token"):
        token = request.cookies.get("cm_jwt_token")

    if token:
        user_info = verify_session_token(token)
        if user_info and user_info.get("id"):
            return str(user_info["id"]), True

    # 2. Check guest session from request.state (set by middleware)
    guest_id = getattr(request.state, "guest_id", None)
    if not guest_id:
        raw_cookie = request.cookies.get("cm_sid")
        verified = _verify_cookie_val(raw_cookie)
        guest_id = verified or f"guest_{uuid.uuid4().hex}"
        request.state.guest_id = guest_id

    return guest_id, False


def _extract_user_id_from_auth_header(auth_header: Optional[str] = None, session_cookie: Optional[str] = None) -> Optional[str]:
    token = None
    if auth_header and auth_header.strip():
        raw = auth_header.strip()
        if raw.lower().startswith("bearer "):
            token = raw[7:].strip()
        else:
            token = raw
    elif session_cookie and session_cookie.strip():
        token = session_cookie.strip()

    if not token:
        return None

    user_info = verify_session_token(token)
    if user_info and user_info.get("id"):
        return str(user_info["id"])
    raise PermissionError("Invalid or expired authentication token.")


# ============================================================================
# CORE CONTROLLER LOGIC
# ============================================================================

def handle_health_check(request_key: Optional[str] = None) -> tuple[Dict[str, Any], int]:
    db_ok = False
    engine = "sqlite"
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT 1;")
        res = cursor.fetchone()
        db_ok = bool(res)
        engine = "postgresql" if hasattr(conn, "_conn") else "sqlite"
        conn.close()
    except Exception:
        db_ok = False

    status_code = 200 if db_ok else 503

    # Bug 3: Public response is sanitized to prevent infrastructure information disclosure
    # Detailed diagnostics only served when authorized with confidential X-Health-Key
    is_authorized = bool(
        HEALTH_KEY and request_key and hmac.compare_digest(str(request_key).strip(), str(HEALTH_KEY).strip())
    )
    if not is_authorized:
        return {"status": "ok" if db_ok else "unavailable"}, status_code

    return {
        "status": "ok" if db_ok else "unavailable",
        "database": "connected" if db_ok else "disconnected",
        "engine": engine,
        "gemini": "configured" if is_ai_configured() else "missing",
        "version": "4.0.0",
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }, status_code


def handle_ask_ai_payload(body: Dict[str, Any], owner_id: str, is_auth: bool) -> tuple[Dict[str, Any], int]:
    question = sanitize_plain_text(body.get("question", ""), 1000).strip()
    if not question:
        return {"detail": "Question text is required."}, 400

    allowed, remaining, limit, reset_at = check_and_increment_ai_usage(owner_id, is_auth)
    if not allowed:
        return {
            "detail": f"Daily AI query limit reached ({limit}/{limit}). Limit resets at midnight UTC.",
            "limit": limit,
            "remaining": 0,
            "resetAt": reset_at,
        }, 429

    resume = body.get("resume") or {}
    skills = resume.get("technicalSkills", [])
    target_role = sanitize_short_field(body.get("targetRole", "Software Engineer"), 80)
    current_view = sanitize_short_field(body.get("currentView", "dashboard"), 40)

    prompt = (
        f"You are the CareerMatch AI Advisor. Provide concise, expert, practical career advice for Indian engineers.\n"
        f"Context:\n"
        f"- Target Role: {target_role}\n"
        f"- Candidate Technical Skills: {', '.join(skills[:12]) if skills else 'None uploaded yet'}\n"
        f"- Current Context View: {current_view}\n\n"
        f"User Question: {question}\n\n"
        f"Answer in 2-3 focused, actionable paragraphs with bullet points where helpful. Be encouraging, honest, and specific to tech hiring standards in India and remote."
    )

    try:
        from backend.ai_service import _call_gemini_text
        answer = _call_gemini_text(prompt)
    except Exception:
        answer = (
            f"Here is strategic advice for **{target_role}**:\n\n"
            f"1. **Core Competencies**: Focus on fundamental system design, SQL query profiling, and clean architecture.\n"
            f"2. **ATS Impact**: Quantify accomplishments in your resume bullets using measurable impact (e.g. latency reduced by 30%, query speed improved 2x).\n"
            f"3. **Proof of Work**: Back your claims with working GitHub repositories containing clean tests and documentation."
        )

    return {
        "answer": answer,
        "remaining": remaining,
        "limit": limit,
        "resetAt": reset_at,
    }, 200


def handle_bootstrap(user_id: Optional[str] = None, owner_id: Optional[str] = None) -> Dict[str, Any]:
    student_profile = get_student_profile(user_id) if user_id else None
    active_resume_id = student_profile.get("activeResumeId") if student_profile else None

    return {
        "authenticated": bool(user_id),
        "user": {
            "id": user_id,
            "fullName": student_profile.get("fullName") if student_profile else "Student",
            "email": student_profile.get("email") if student_profile else "",
            "role": "student",
        } if user_id else None,
        "dashboard": get_dashboard_metrics(active_resume_id, owner_id=owner_id),
        "roles": get_roles_catalog(),
        "defaultWeights": DEFAULT_WEIGHTS,
        "defaultPriWeights": DEFAULT_PRI_WEIGHTS,
        "studentProfile": student_profile,
    }


def handle_parse_resume_payload(body: Dict[str, Any], owner_id: str = "legacy_unowned") -> Dict[str, Any]:
    filename = sanitize_short_field(body.get("filename", "Uploaded_Resume.txt"), 120)
    base64_data = body.get("base64Data", "")
    pasted_text = body.get("pastedText", "")
    dont_save = bool(body.get("dontSave", False))

    parse_started = time.perf_counter()
    if base64_data:
        if "," in base64_data:
            base64_data = base64_data.split(",", 1)[1]
        raw_bytes = base64.b64decode(base64_data)
        extracted_text = extract_text_from_file_bytes(filename, raw_bytes)
    elif pasted_text and len(str(pasted_text).strip()) >= 20:
        extracted_text = sanitize_plain_text(str(pasted_text), 50000)
        filename = "Pasted_Resume.txt"
    else:
        raise ValueError("Please provide a valid PDF, DOCX, or TXT resume file or paste at least 20 characters of resume text.")

    # Skill extraction is deterministic and already validates every skill against
    # the resume text. A second Gemini extraction request duplicated this work and
    # added one full network round-trip to every upload.
    profile = parse_resume_text_to_profile(extracted_text, filename)
    logger.info(
        "resume_parse_timing extraction_and_profile_parse_ms=%d text_chars=%d skills=%d",
        round((time.perf_counter() - parse_started) * 1000),
        len(extracted_text),
        len(profile.get("technicalSkills", [])),
    )
    if not dont_save:
        save_resume(profile, owner_id=owner_id)
    return {
        "resume": profile,
        "source": profile.get("extractionSource", "template"),
        "saved": not dont_save,
        "dashboard": get_dashboard_metrics(profile["id"] if not dont_save else None, owner_id=owner_id),
    }


def handle_analyze_payload(body: Dict[str, Any], owner_id: str = "legacy_unowned") -> Dict[str, Any]:
    resume = body.get("resume")
    resume_id = body.get("resumeId")
    dont_save = bool(body.get("dontSave", False))

    if not resume and resume_id:
        resume = get_resume_by_id(str(resume_id), owner_id=owner_id)

    if not resume or not isinstance(resume, dict):
        raise ValueError("Candidate resume profile is required for analysis.")

    if not dont_save:
        save_resume(resume, owner_id=owner_id)

    raw_role = body.get("roleTitle")
    if not raw_role or not str(raw_role).strip() or str(raw_role).strip() == "Select role...":
        raise ValueError("Target role is required for career match analysis.")
    role_title = sanitize_short_field(str(raw_role).strip(), 100)
    goal_company = sanitize_short_field(body.get("goalCompany", ""), 100)
    custom_jd = sanitize_plain_text(body.get("customJdText", ""), 20000)
    job_url = sanitize_short_field(body.get("jobUrl", ""), 300)
    weights = body.get("weights") or DEFAULT_WEIGHTS
    custom_focus = sanitize_short_field(body.get("customFocus", ""), 200)
    persist_record = bool(body.get("persistRecord", True)) and not dont_save

    analysis_started = time.perf_counter()
    active_job = resolve_job_profile(role_title, goal_company, custom_jd, job_url)
    match_started = time.perf_counter()
    match_result = match_resume_to_job(resume, active_job, weights)
    skill_gaps = build_skill_gaps(match_result, active_job["title"])
    roadmap_nodes = build_roadmap_tree_nodes(match_result, skill_gaps)
    logger.info(
        "resume_analysis_timing matching_ms=%d missing_skills=%d",
        round((time.perf_counter() - match_started) * 1000),
        len(skill_gaps),
    )

    intelligence_started = time.perf_counter()
    intelligence = generate_career_intelligence(
        resume=resume,
        target_role=active_job["title"],
        goal_company=active_job.get("companyName") or active_job.get("company", ""),
        missing_skills=[g["skillName"] for g in skill_gaps],
        custom_focus=custom_focus,
    )
    logger.info(
        "resume_analysis_timing gemini_and_intelligence_ms=%d source=%s",
        round((time.perf_counter() - intelligence_started) * 1000),
        intelligence.get("source", "template"),
    )

    ats_started = time.perf_counter()
    ats_eval = evaluate_ats_resume({"resume": resume, "targetRole": active_job["title"]})
    logger.info(
        "resume_analysis_timing ats_ms=%d",
        round((time.perf_counter() - ats_started) * 1000),
    )
    ats_score = float(ats_eval.get("atsScore", 0.0))

    analysis_id = 0
    if persist_record:
        analysis_id = save_analysis_record(
            resume_id=resume["id"],
            candidate_name=resume.get("contact", {}).get("name", "Candidate"),
            target_role=active_job["title"],
            goal_company=active_job.get("companyName") or active_job.get("company", ""),
            match_result=match_result,
            skill_gaps=skill_gaps,
            roadmap=intelligence.get("stages", roadmap_nodes),
            advisor=intelligence.get("advisor", {}),
            projects=intelligence.get("projects", []),
            improvements=intelligence.get("improvements", {}),
            ats_score=ats_score,
            ats_report=ats_eval,
            owner_id=owner_id,
        )

    completed_nodes = get_roadmap_progress(resume["id"], active_job["title"], owner_id=owner_id) if not dont_save else {}
    stages = intelligence.get("stages", roadmap_nodes)
    logger.info(
        "resume_analysis_timing total_before_response_ms=%d",
        round((time.perf_counter() - analysis_started) * 1000),
    )

    return {
        "analysisId": analysis_id,
        "saved": not dont_save,
        "source": intelligence.get("source", "template"),
        "aiError": intelligence.get("aiError"),
        "resume": resume,
        "activeJob": active_job,
        "matchResult": match_result,
        "skillGaps": skill_gaps,
        "roadmapNodes": roadmap_nodes,
        "completedNodes": completed_nodes,
        "stages": stages,
        "advisor": intelligence.get("advisor", {}),
        "projects": intelligence.get("projects", []),
        "improvements": intelligence.get("improvements", {}),
        "atsReport": ats_eval,
        "dashboard": get_dashboard_metrics(resume["id"] if not dont_save else None, owner_id=owner_id),
        # Aliases for 061fe98 compatibility
        "job": active_job,
        "match": match_result,
        "roadmap": stages,
        "ats": ats_eval,
    }


def handle_load_history_record(analysis_id: int, owner_id: str) -> Dict[str, Any]:
    record = get_analysis_by_id(analysis_id, owner_id=owner_id)
    if not record:
        raise ValueError("Analysis record not found.")

    resume = get_resume_by_id(record["resumeId"], owner_id=owner_id) or {
        "id": record["resumeId"],
        "contact": {"name": record["candidateName"], "email": "", "phone": "", "location": ""},
        "targetRole": record["targetRole"],
        "technicalSkills": record.get("matchedSkills", []),
        "softSkills": [],
        "education": [],
        "experience": [],
        "projects": [],
        "certifications": [],
    }
    active_job = resolve_job_profile(record["targetRole"], record["goalCompany"])
    match_result = {
        "overallScore": float(record.get("overallScore", 0.0)),
        "mandatorySatisfiedPct": float(record.get("mandatoryMetPct", 0.0)),
        "preferredSatisfiedPct": float(record.get("preferredMetPct", 0.0)),
        "projectsExperienceScore": 0.0,
        "educationScore": 0.0,
        "matchedSkills": record.get("matchedSkills", []),
        "partialSkills": record.get("partialSkills", []),
        "missingSkills": record.get("missingSkills", []),
    }
    skill_gaps = record.get("skillGaps") or build_skill_gaps(match_result, active_job["title"])
    roadmap_nodes = build_roadmap_tree_nodes(match_result, skill_gaps)
    completed_nodes = get_roadmap_progress(record["resumeId"], record["targetRole"], owner_id=owner_id)
    stages = record.get("stages") or record.get("roadmap") or roadmap_nodes
    ats_eval = record.get("atsReport") or evaluate_ats_resume({"resume": resume, "targetRole": record["targetRole"]})

    return {
        "analysisId": record["id"],
        "id": record["id"],
        "source": "sqlite_history",
        "aiError": None,
        "saved": True,
        "resume": resume,
        "activeJob": active_job,
        "matchResult": match_result,
        "skillGaps": skill_gaps,
        "roadmapNodes": roadmap_nodes,
        "completedNodes": completed_nodes,
        "stages": stages,
        "advisor": record.get("advisor", {}),
        "projects": record.get("projects", []),
        "improvements": record.get("improvements", {}),
        "atsReport": ats_eval,
        "dashboard": get_dashboard_metrics(record["resumeId"], owner_id=owner_id),
        # Backward-compatible aliases
        "job": active_job,
        "match": match_result,
        "roadmap": stages,
        "ats": ats_eval,
        # Flat history fields
        "resumeId": record["resumeId"],
        "candidateName": record["candidateName"],
        "targetRole": record["targetRole"],
        "goalCompany": record["goalCompany"],
        "overallScore": record.get("overallScore", match_result.get("overallScore", 0)),
        "mandatoryMetPct": record.get("mandatoryMetPct", match_result.get("mandatorySatisfiedPct", 0)),
        "preferredMetPct": record.get("preferredMetPct", match_result.get("preferredSatisfiedPct", 0)),
        "matchedSkills": record.get("matchedSkills", match_result.get("matchedSkills", [])),
        "partialSkills": record.get("partialSkills", match_result.get("partialSkills", [])),
        "missingSkills": record.get("missingSkills", match_result.get("missingSkills", [])),
        "createdAt": record.get("createdAt", ""),
    }


def handle_update_roadmap_progress_payload(body: Dict[str, Any], owner_id: str = "legacy_unowned") -> Dict[str, Any]:
    resume_id = sanitize_short_field(body.get("resumeId", ""), 80)
    target_role = sanitize_short_field(body.get("targetRole", ""), 100)
    completed = body.get("completedNodes", {})
    if not resume_id or not target_role or not isinstance(completed, dict):
        raise ValueError("resumeId, targetRole, and completedNodes dict are required.")
    clean_map = {sanitize_short_field(k, 80): bool(v) for k, v in list(completed.items())[:100]}
    saved = save_roadmap_progress(resume_id, target_role, clean_map, owner_id=owner_id)
    return {"completedNodes": saved}


def handle_update_skills_payload(body: Dict[str, Any], owner_id: str = "legacy_unowned") -> Dict[str, Any]:
    resume_id = sanitize_short_field(body.get("resumeId", ""), 80)
    raw_skills = body.get("skills", [])
    if not isinstance(raw_skills, list):
        raise ValueError("skills must be a list of strings.")

    clean_skills: List[str] = []
    for s in raw_skills[:50]:
        cs = sanitize_short_field(s, 60)
        if cs and cs not in clean_skills:
            clean_skills.append(cs)

    updated = update_resume_skills(resume_id, clean_skills, owner_id=owner_id)
    if not updated:
        raise ValueError("Resume profile not found in database.")
    return {"resume": updated}


# ============================================================================
# FASTAPI APPLICATION DEFINITION
# ============================================================================

app = FastAPI(
    title="CareerMatch AI API",
    description="Unified AI Career Intelligence, Skill Development & Placement Readiness Platform",
    version="4.0.0",
)

# Parse CORS origins from environment
if CORS_ORIGINS:
    allowed_origins = [o.strip() for o in CORS_ORIGINS.split(",") if o.strip()]
elif APP_ENV == "production":
    allowed_origins = []  # Strict same-origin in production
else:
    allowed_origins = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"],
    allow_headers=["*"],
)


@app.middleware("http")
async def session_and_security_middleware(request: Request, call_next: Any) -> Any:
    # 1. Resolve or establish guest identity
    raw_cookie = request.cookies.get("cm_sid")
    verified_guest = _verify_cookie_val(raw_cookie)
    need_new_cookie = False

    if verified_guest:
        request.state.guest_id = verified_guest
    else:
        new_guest_id = f"guest_{uuid.uuid4().hex}"
        request.state.guest_id = new_guest_id
        need_new_cookie = True

    # 2. Process request
    response = await call_next(request)

    # 3. Attach signed cm_sid cookie if new or missing
    if need_new_cookie:
        is_secure = request.url.scheme == "https" or APP_ENV == "production"
        signed_val = _sign_cookie_val(request.state.guest_id)
        response.set_cookie(
            key="cm_sid",
            value=signed_val,
            httponly=True,
            samesite="lax",
            secure=is_secure,
            max_age=GUEST_DATA_TTL_DAYS * 86400,
            path="/",
        )

    # 4. Enforce strict production security headers and strip server fingerprints
    if "Server" in response.headers:
        del response.headers["Server"]
    if "X-Powered-By" in response.headers:
        del response.headers["X-Powered-By"]

    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none';"
    )

    if request.url.scheme == "https" or APP_ENV == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"

    return response


# ============================================================================
# API ROUTE DEFINITIONS
# ============================================================================

@app.get("/api/health")
@app.head("/api/health")
async def api_health(request: Request) -> Any:
    key = request.headers.get("X-Health-Key")
    res, code = handle_health_check(key)
    return JSONResponse(res, status_code=code)


@app.get("/api/roles")
async def api_roles() -> Dict[str, Any]:
    return {"roles": get_roles_catalog(), "categories": get_roles_by_category()}


@app.get("/api/bootstrap")
async def api_bootstrap(owner_info: Tuple[str, bool] = Depends(get_owner)) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    user_id = owner_id if is_auth else None
    return handle_bootstrap(user_id=user_id, owner_id=owner_id)


@app.get("/api/dashboard")
async def api_dashboard(
    resumeId: Optional[str] = None,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    return get_dashboard_metrics(resumeId, owner_id=owner_id)


@app.post("/api/resume/parse")
async def api_parse_resume(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"parse_{owner_id}", max_requests=15, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Resume parse rate limit reached. Please wait {retry}s.")

    try:
        body = await request.json()
        return await run_in_threadpool(handle_parse_resume_payload, body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to parse resume: {exc}")


@app.post("/api/resume/upload")
async def api_upload_multipart(
    file: UploadFile = File(...),
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"upload_{owner_id}", max_requests=10, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Upload rate limit reached. Please wait {retry}s.")

    try:
        file_bytes = await file.read()
        if len(file_bytes) > 5 * 1024 * 1024:
            raise ValueError("Uploaded file exceeds maximum allowed size of 5 MB.")
        safe_filename = os.path.basename(file.filename or "resume.pdf")
        text = await run_in_threadpool(extract_text_from_file_bytes, safe_filename, file_bytes)
        profile = await run_in_threadpool(parse_resume_text_to_profile, text, safe_filename)
        await run_in_threadpool(save_resume, profile, owner_id=owner_id)
        return {"resume": profile, "dashboard": get_dashboard_metrics(profile["id"], owner_id=owner_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/analyze")
async def api_analyze(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"analyze_{owner_id}", max_requests=10, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Analysis rate limit reached. Please wait {retry}s.")

    try:
        body = await request.json()
        return await run_in_threadpool(handle_analyze_payload, body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Analysis failed: {exc}")


@app.put("/api/resume/skills")
async def api_update_skills(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return handle_update_skills_payload(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ============================================================================
# AI RESUME BUILDER & TEMPLATE STUDIO ENDPOINTS
# ============================================================================

@app.get("/api/builder/templates")
async def api_builder_templates() -> Dict[str, Any]:
    """Return catalog of all 8 original resume templates and their metadata."""
    return {"templates": TEMPLATES_METADATA}


@app.get("/api/builder/sample-profiles")
async def api_builder_sample_profiles() -> Dict[str, Any]:
    """Return 3 canonical fictional test profiles (Fresher, Software Engineer, Data Scientist)."""
    return {"profiles": FICTIONAL_TEST_PROFILES}


@app.post("/api/builder/parse")
async def api_builder_parse(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    """
    Parse uploaded file (PDF/DOCX/TXT) or pasted text into normalized builder profile.
    Stateless / session-isolated: does not overwrite existing career profile or scores.
    """
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"builder_parse_{owner_id}", max_requests=20, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Rate limit reached. Please wait {retry}s.")

    try:
        body = await request.json()
        filename = sanitize_short_field(body.get("filename", "Uploaded_Resume.pdf"), 120)
        base64_data = body.get("base64Data", "")
        pasted_text = body.get("pastedText", "")

        if base64_data:
            if "," in base64_data:
                base64_data = base64_data.split(",", 1)[1]
            raw_bytes = base64.b64decode(base64_data)
            extracted_text = extract_text_from_file_bytes(filename, raw_bytes)
        elif pasted_text and len(str(pasted_text).strip()) >= 20:
            extracted_text = sanitize_plain_text(str(pasted_text), 50000)
            filename = "Pasted_Resume.txt"
        else:
            raise ValueError("Please upload a PDF, DOCX, or TXT file or paste at least 20 characters of resume text.")

        profile = parse_resume_text_to_profile(extracted_text, filename)
        if is_ai_configured():
            try:
                ai_structured = extract_structured_resume_with_gemini(extracted_text)
                if ai_structured and isinstance(ai_structured, dict):
                    if ai_structured.get("personalInfo"):
                        for k, v in ai_structured["personalInfo"].items():
                            if v and str(v).strip():
                                profile["personalInfo"][k] = v
                                if k == "full_name":
                                    profile["basics"]["name"] = v
                    if ai_structured.get("summary") and len(str(ai_structured["summary"]).strip()) >= 15:
                        profile["summary"] = str(ai_structured["summary"]).strip()
                    if ai_structured.get("workExperience") and len(ai_structured["workExperience"]) > 0:
                        profile["workExperience"] = ai_structured["workExperience"]
                        profile["experience"] = ai_structured["workExperience"]
                    if ai_structured.get("education") and len(ai_structured["education"]) > 0:
                        profile["education"] = ai_structured["education"]
                    if ai_structured.get("projects") and len(ai_structured["projects"]) > 0:
                        profile["projects"] = ai_structured["projects"]
                    if ai_structured.get("technicalSkills") and len(ai_structured["technicalSkills"]) > 0:
                        for s in ai_structured["technicalSkills"]:
                            if s not in profile["skills"]["technical"]:
                                profile["skills"]["technical"].append(s)
                                profile["technicalSkills"].append(s)
                    profile["extractionSource"] = "ai"
            except Exception as ai_err:
                logger.info("AI structured resume parse skipped, keeping deterministic parse: %s", ai_err)

        val = validate_resume_profile(profile, body.get("templateId", "modern_ats"))
        return {
            "profile": profile,
            "validation": val,
            "filename": filename,
            "source": "upload" if base64_data else "pasted",
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Builder resume parsing error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to parse resume: {exc}")


@app.post("/api/builder/validate")
async def api_builder_validate(request: Request) -> Dict[str, Any]:
    """Validate normalized profile data against template requirements."""
    try:
        body = await request.json()
        profile = body.get("profile", {})
        template_id = body.get("templateId", "modern_ats")
        result = validate_resume_profile(profile, template_id)
        return result
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Validation failed: {exc}")


@app.post("/api/builder/generate")
async def api_builder_generate(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Response:
    """
    Generate high-fidelity A4 PDF resume and return download stream.
    Guest & Logged-In support, strict validation check, safe filename.
    """
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"builder_gen_{owner_id}", max_requests=25, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Generation rate limit reached. Please wait {retry}s.")

    try:
        body = await request.json()
        profile = body.get("profile", {})
        template_id = body.get("templateId", "modern_ats")

        # Confirm validation before generating
        val = validate_resume_profile(profile, template_id)
        if not val["valid"]:
            raise ValueError(f"Resume validation failed: {'; '.join(val['errors'])}")

        gen = ResumePdfGenerator(profile, template_id)
        pdf_bytes = await run_in_threadpool(gen.build_pdf_bytes)

        # Sanitize candidate name for filename
        raw_name = val.get("candidateName", "Candidate")
        clean_name = re.sub(r"[^A-Za-z0-9_\- ]", "", raw_name).strip().replace(" ", "_") or "Candidate"
        download_filename = f"{clean_name}_Resume.pdf"

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{download_filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
                "X-Resume-Template": template_id,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Builder PDF generation error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to generate resume PDF: {exc}")


@app.post("/api/builder/generate-docx")
async def api_builder_generate_docx(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Response:
    """
    Generate styled, ATS-friendly Word document (.docx) and return download stream.
    Guest & Logged-In support, strict validation check, safe filename.
    """
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"builder_docx_{owner_id}", max_requests=25, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Generation rate limit reached. Please wait {retry}s.")

    try:
        body = await request.json()
        profile = body.get("profile", {})
        template_id = body.get("templateId", "editorial_serif")
        accent_color = body.get("accentColor")

        val = validate_resume_profile(profile, template_id)
        if not val["valid"]:
            raise ValueError(f"Resume validation failed: {'; '.join(val['errors'])}")

        gen = ResumeDocxGenerator(profile, template_id, accent_color)
        docx_bytes = await run_in_threadpool(gen.build_docx_bytes)

        raw_name = val.get("candidateName", "Candidate")
        clean_name = re.sub(r"[^A-Za-z0-9_\- ]", "", raw_name).strip().replace(" ", "_") or "Candidate"
        download_filename = f"{clean_name}_Resume.docx"

        return Response(
            content=docx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={
                "Content-Disposition": f'attachment; filename="{download_filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
                "X-Resume-Template": template_id,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("Builder DOCX generation error: %s", exc)
        raise HTTPException(status_code=500, detail=f"Failed to generate resume DOCX: {exc}")


@app.post("/api/builder/save-to-profile")
async def api_builder_save_to_profile(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    """
    Explicit user action: save builder profile data to the logged-in student account.
    Requires authenticated session; does not alter readiness scores or test histories.
    """
    owner_id, is_auth = owner_info
    if not is_auth:
        raise HTTPException(status_code=401, detail="Authentication required to save profile to account.")

    body = await request.json()
    profile = body.get("profile", {})

    pinfo = profile.get("personalInfo", {})
    name = pinfo.get("full_name") or profile.get("contact", {}).get("name", "")
    email = pinfo.get("email") or profile.get("contact", {}).get("email", "")

    # Update student profile safely
    profile_payload = {
        "fullName": name,
        "email": email,
        "githubUsername": re.sub(r"^https?://(?:www\.)?github\.com/", "", pinfo.get("github", "")).strip("/"),
        "linkedinUrl": pinfo.get("linkedin", ""),
    }
    edu = profile.get("education", [])
    if edu:
        profile_payload["educationDegree"] = edu[0].get("degree", "")
        profile_payload["institution"] = edu[0].get("institution", "")
        profile_payload["graduationYear"] = edu[0].get("year", "")

    updated = update_student_profile(profile_payload, user_id=owner_id)
    return {"status": "ok", "message": "Resume profile saved to account.", "studentProfile": updated}


@app.put("/api/roadmap/progress")
async def api_update_roadmap_progress(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return handle_update_roadmap_progress_payload(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/history/{analysis_id}")
async def api_get_history(
    analysis_id: int,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        return handle_load_history_record(analysis_id, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/history/{analysis_id}")
async def api_delete_history(
    analysis_id: int,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    existing = get_analysis_by_id(analysis_id, owner_id=owner_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Analysis record not found.")
    res_id = existing.get("resumeId")
    delete_analysis_record(analysis_id, owner_id=owner_id)
    return {"dashboard": get_dashboard_metrics(res_id, owner_id=owner_id)}


# ---- CareerMatch AI Authentication & Modules ----

@app.post("/api/auth/sign-up/email")
@app.post("/api/auth/register")
async def api_auth_register(request: Request) -> Dict[str, Any]:
    client_ip = request.client.host if request.client and request.client.host else "unknown"
    allowed, retry = rate_limiter.is_allowed(f"auth_reg_{client_ip}", max_requests=5, window_seconds=3600)
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many registration attempts. Please try again later.")

    try:
        body = await request.json()
        return register_user(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/auth/sign-in/email")
@app.post("/api/auth/login")
async def api_auth_login(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    client_ip = request.client.host if request.client and request.client.host else "unknown"
    allowed, retry = rate_limiter.is_allowed(f"auth_login_{client_ip}", max_requests=5, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Too many login attempts. Please try again in {retry} seconds.")

    try:
        body = await request.json()
        login_res = login_user(body, client_ip=client_ip)
        # Attach current browser's guest data to the user account on sign-in
        guest_id, _ = owner_info
        if guest_id and guest_id.startswith("guest_"):
            user_id = login_res.get("user", {}).get("id")
            if user_id:
                claim_guest_data(guest_id, user_id)
        return login_res
    except PermissionError as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=401, detail=str(exc))


@app.get("/api/auth/me")
@app.get("/api/auth/get-session")
async def api_auth_get_session(
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    if not is_auth:
        raise HTTPException(status_code=401, detail="Authentication required.")
    profile = get_student_profile(owner_id)
    return {
        "user": {
            "id": owner_id,
            "fullName": profile.get("fullName") if profile else "Student",
            "email": profile.get("email") if profile else "",
            "role": "student",
        },
        "session": {"userId": owner_id},
        "profile": profile,
    }


@app.post("/api/auth/sign-out")
@app.post("/api/auth/logout")
async def api_auth_logout(response: Response) -> Dict[str, Any]:
    response.delete_cookie("better-auth.session_token", path="/")
    response.delete_cookie("cm_jwt_token", path="/")
    return {"success": True, "message": "Signed out successfully."}


@app.post("/api/profile/import")
async def api_profile_import(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    if not is_auth:
        raise HTTPException(status_code=401, detail="Authentication required.")
    try:
        body = await request.json()
        return import_student_profile(owner_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/profile")
async def api_get_profile(owner_info: Tuple[str, bool] = Depends(get_owner)) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    return {"profile": get_student_profile(owner_id) if is_auth else None}


@app.put("/api/profile")
async def api_update_profile(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    try:
        body = await request.json()
        return {"profile": update_student_profile(body, owner_id if is_auth else "guest")}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/profile/export")
async def api_profile_export(
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Response:
    """Export complete user data payload for data portability under DPDP Act & GDPR."""
    owner_id, is_auth = owner_info
    data = export_owner_records(owner_id, is_authenticated=is_auth)
    content = json.dumps(data, indent=2, ensure_ascii=False)
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    filename = f"careermatch_data_export_{timestamp}.json"
    return Response(
        content=content,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate",
        },
    )


@app.delete("/api/profile/delete")
async def api_profile_delete(
    response: Response,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    """Permanently delete all user records from database (Right to Erasure)."""
    owner_id, is_auth = owner_info
    result = delete_owner_records(owner_id, is_authenticated=is_auth)
    response.delete_cookie(key="cm_sid", path="/")
    return result


@app.post("/api/auth/logout")
async def api_auth_logout(response: Response) -> Dict[str, Any]:
    """Clear session cookies and authenticate status."""
    response.delete_cookie(key="cm_sid", path="/")
    return {"status": "ok", "message": "Signed out successfully."}


@app.post("/api/jobs/market")
async def api_jobs_market(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
        return fetch_job_market_intelligence(body)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/interview/start")
async def api_interview_start(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return start_interview_session(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/interview/answer")
async def api_interview_answer(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return submit_interview_answer(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/interview/history")
async def api_interview_history(
    resumeId: Optional[str] = None,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    return get_interview_history(resumeId, owner_id=owner_id)


@app.post("/api/ats/evaluate")
async def api_ats_evaluate(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return evaluate_ats_resume(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/github/analyze")
async def api_github_analyze(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        result = analyze_github_portfolio(body, owner_id=owner_id)
        if result.get("error"):
            raise HTTPException(status_code=400, detail=result["error"])
        return result
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/roadmap/adaptive")
async def api_roadmap_adaptive(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return get_adaptive_roadmap(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/roadmap/task")
async def api_roadmap_task(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return toggle_learning_task(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/roadmap/quiz")
async def api_roadmap_quiz(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return submit_roadmap_stage_quiz(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/assessment/generate")
async def api_assessment_generate(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return generate_skill_assessment(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/assessment/submit")
async def api_assessment_submit(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return submit_skill_assessment(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/assessment/hint")
async def api_assessment_hint(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    """Provide on-demand tiered hint with score penalty."""
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return get_assessment_hint(body, owner_id=owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/assessment/history")
async def api_assessment_history(
    resumeId: Optional[str] = None,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    return get_assessment_history(resumeId, owner_id=owner_id)


@app.post("/api/career/compare")
async def api_career_compare(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return compare_career_paths(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/readiness/index")
async def api_readiness_index(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    try:
        body = await request.json()
        return compute_placement_readiness_index(body, owner_id=owner_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/ai/status")
async def api_ai_status() -> Dict[str, Any]:
    return {"enabled": is_ai_configured()}


@app.get("/api/ai/usage")
async def api_ai_usage(owner_info: Tuple[str, bool] = Depends(get_owner)) -> Dict[str, Any]:
    owner_id, is_auth = owner_info
    return get_ai_usage(owner_id, is_auth)



@app.post("/api/learning/resources")
async def api_learning_resources(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Dict[str, Any]:
    owner_id, _ = owner_info
    allowed, retry = rate_limiter.is_allowed(f"learn_{owner_id}", max_requests=30, window_seconds=60)
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Too many requests. Please wait {retry}s.")
    try:
        body = await request.json()
        skill = str(body.get("skill", "")).strip()
        if not skill:
            raise ValueError("Skill name is required.")
        target_role = str(body.get("targetRole", "")).strip()
        use_ai = bool(body.get("useAi", False))
        return await run_in_threadpool(get_skill_learning_resources, skill, target_role, use_ai)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to load learning resources: {exc}")


@app.post("/api/ai/ask")
async def api_ai_ask(
    request: Request,
    owner_info: Tuple[str, bool] = Depends(get_owner),
) -> Any:
    owner_id, is_auth = owner_info
    try:
        body = await request.json()
    except Exception:
        body = {}
    res, code = handle_ask_ai_payload(body, owner_id, is_auth)
    return JSONResponse(res, status_code=code)


# Mount static frontend assets
if os.path.isdir(FRONTEND_DIR):
    app.mount("/frontend", StaticFiles(directory=FRONTEND_DIR), name="frontend")
    css_dir = os.path.join(FRONTEND_DIR, "css")
    js_dir = os.path.join(FRONTEND_DIR, "js")
    assets_dir = os.path.join(FRONTEND_DIR, "assets")
    if os.path.isdir(css_dir):
        app.mount("/css", StaticFiles(directory=css_dir), name="css")
    if os.path.isdir(js_dir):
        app.mount("/js", StaticFiles(directory=js_dir), name="js")
    if os.path.isdir(assets_dir):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

node_modules_dir = os.path.join(ROOT_DIR, "node_modules")
if os.path.isdir(node_modules_dir):
    app.mount("/node_modules", StaticFiles(directory=node_modules_dir), name="node_modules")


@app.get("/")
@app.head("/")
@app.get("/index.html")
@app.head("/index.html")
async def serve_index() -> Any:
    frontend_html = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.isfile(frontend_html):
        return FileResponse(frontend_html)
    return FileResponse(os.path.join(ROOT_DIR, "index.html"))


@app.get("/favicon.ico")
@app.head("/favicon.ico")
async def serve_favicon() -> Any:
    fav_path = os.path.join(FRONTEND_DIR, "assets", "favicon.svg")
    if os.path.isfile(fav_path):
        return FileResponse(fav_path, media_type="image/svg+xml")
    return Response(status_code=204)


def run_server() -> None:
    port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    import uvicorn  # type: ignore

    print(f"Starting CareerMatch AI (FastAPI/Uvicorn) on http://{host}:{port}")
    uvicorn.run("backend.main:app", host=host, port=port, log_level="info")


if __name__ == "__main__":
    run_server()
