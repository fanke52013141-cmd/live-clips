"""正式交付素材授权门禁；自有声明不等于平台或第三方认证。"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from studio.export.delivery import DeliveryError, canonical_hash
from studio.export.platforms import get_platform
from studio.models import StudioLicense, StudioMaterial, StudioProject
from studio.review_service import begin_review_write, lock_review_project


def rights_snapshot(s: Session, material: StudioMaterial, platform: str) -> dict:
    name = get_platform(platform)["name"]
    if not material.license_id:
        raise DeliveryError(f"{name}：素材没有授权记录，请先保存自有素材声明或关联授权凭证")
    lic = s.get(StudioLicense, material.license_id)
    if lic is None:
        raise DeliveryError(f"{name}：授权记录已失效，请检查凭证")
    exp = lic.expires_at
    if isinstance(exp, datetime):
        exp = exp.date()
    if exp and exp < date.today():
        raise DeliveryError(f"{name}：素材授权已过期")
    scope = lic.scope or {}
    platforms = scope.get("platforms")
    if not isinstance(platforms, list) or platform not in platforms:
        raise DeliveryError(f"{name}：素材授权不包含该平台")
    if scope.get("derive") is False or scope.get("publish") is False:
        raise DeliveryError(f"{name}：素材授权不允许剪辑发布")
    self_declared = scope.get("type") == "self_declared"
    if self_declared and scope.get("material_fingerprint") != material.fingerprint:
        raise DeliveryError(f"{name}：自有素材声明与当前素材不一致")
    if not self_declared and not lic.proof_path:
        raise DeliveryError(f"{name}：第三方授权未关联凭证")
    return {
        "license_id": lic.id, "type": "self_declared" if self_declared else "third_party_record",
        "platform": platform, "expires_on": exp.isoformat() if exp else None,
        "revision": canonical_hash([lic.id, lic.licensor, scope, lic.proof_path, exp.isoformat() if exp else None]),
    }


def declare_owned_material(
    sf: sessionmaker[Session], project_id: str, platforms: list[str], *, confirmed: bool,
) -> dict:
    if not confirmed or not platforms:
        raise DeliveryError("必须明确确认拥有本素材剪辑及发布权，并选择声明适用的平台")
    scoped = sorted(set(platforms))
    for platform in scoped:
        get_platform(platform)
    with sf() as s:
        begin_review_write(s)
        lock_review_project(s, project_id)
        project = s.get(StudioProject, project_id)
        if project is None:
            raise DeliveryError("项目不存在")
        material = s.execute(
            select(StudioMaterial).where(StudioMaterial.id == project.material_id).with_for_update()
        ).scalar_one_or_none()
        if material is None or material.source_type != "local_file":
            raise DeliveryError("只有用户本地导入的素材可以提交自有素材声明")
        old = s.get(StudioLicense, material.license_id) if material.license_id else None
        if material.license_id and (old is None or (old.scope or {}).get("type") != "self_declared"):
            raise DeliveryError("素材已有授权关联，不可用自我声明覆盖现有授权")
        if old is not None and (old.scope or {}).get("platforms") == scoped and (
            (old.scope or {}).get("material_fingerprint") == material.fingerprint
        ):
            return {"status": "self_declared", "platforms": scoped, "license_id": old.id}
        row = StudioLicense(
            licensor="用户自我声明（未核验）",
            scope={
                "type": "self_declared", "platforms": scoped, "derive": True, "publish": True,
                "material_fingerprint": material.fingerprint,
                "declared_at": datetime.now(timezone.utc).isoformat(),
            },
            notes="由用户明确声明拥有剪辑并发布至所选平台的权利，系统不作权利认证。",
        )
        s.add(row)
        s.flush()
        material.license_id = row.id
        s.commit()
        return {"status": "self_declared", "platforms": scoped, "license_id": row.id}
