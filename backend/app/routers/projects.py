import uuid
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional
from app.database import get_db
from app.models import Project, FactSynthesis

router = APIRouter(prefix="/api/projects", tags=["projects"])


class ProjectCreate(BaseModel):
    name: str
    description: str = ""
    domain: str = ""


class ProjectUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    domain: Optional[str] = None
    current_stage: Optional[int] = None


@router.get("")
def list_projects(db: Session = Depends(get_db)):
    projects = db.query(Project).order_by(Project.updated_at.desc()).all()
    return [_serialize(p) for p in projects]


@router.post("")
def create_project(body: ProjectCreate, db: Session = Depends(get_db)):
    project = Project(
        id=str(uuid.uuid4()),
        name=body.name,
        description=body.description,
        domain=body.domain,
        current_stage=1,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return _serialize(project)


@router.get("/{project_id}")
def get_project(project_id: str, db: Session = Depends(get_db)):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다")
    return _serialize(project)


@router.put("/{project_id}")
def update_project(project_id: str, body: ProjectUpdate, db: Session = Depends(get_db)):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다")
    if body.name is not None:
        project.name = body.name
    if body.description is not None:
        project.description = body.description
    if body.domain is not None:
        project.domain = body.domain
    if body.current_stage is not None:
        project.current_stage = body.current_stage
    project.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(project)
    return _serialize(project)


@router.delete("/{project_id}")
def delete_project(project_id: str, db: Session = Depends(get_db)):
    project = db.query(Project).filter(Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=404, detail="프로젝트를 찾을 수 없습니다")
    db.delete(project)
    db.commit()
    return {"ok": True}


def _serialize(p: Project):
    return {
        "id": p.id,
        "name": p.name,
        "description": p.description,
        "domain": p.domain,
        "current_stage": p.current_stage,
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


@router.get("/{project_id}/fact-synthesis")
def get_fact_synthesis(project_id: str, db: Session = Depends(get_db)):
    """프로젝트의 최신 크로스-팩트 합성 결과를 반환한다."""
    row = (
        db.query(FactSynthesis)
        .filter(FactSynthesis.project_id == project_id)
        .order_by(FactSynthesis.created_at.desc())
        .first()
    )
    if not row:
        return None
    return {
        "id": row.id,
        "project_id": row.project_id,
        "clusters_json": row.clusters_json,
        "overall_insight": row.overall_insight,
        "fact_count": row.fact_count,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
