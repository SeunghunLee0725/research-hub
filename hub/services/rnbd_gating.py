"""제품 트랙 프로젝트는 그 트랙의 게이트를 지나야 작업이 열린다(E6: 코드 개발은 G2 부터)."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from hub.db.rnbd import Gate, Product, ProductTrack

# 트랙 → 지나야 하는 게이트. 설계는 요구사항 승인 뒤, 펌웨어·소프트웨어는 설계 동결 뒤, 테스트는 검수 뒤
TRACK_REQUIRES = {"design": "G1", "fw": "G2", "sw": "G2", "test": "G4"}
TRACK_LABELS = {"design": "설계", "fw": "펌웨어", "sw": "소프트웨어", "test": "테스트"}


def blocked_reason(db: Session, project_id: int) -> str | None:
    """제품 트랙이 아직 잠겨 있으면 그 이유, 아니면 None."""
    row = db.execute(select(ProductTrack.track, Product).join(Product, Product.id == ProductTrack.product_id)
                     .where(ProductTrack.project_id == project_id)).first()
    if row is None:
        return None
    track, product = row
    code = TRACK_REQUIRES[track]
    passed = db.scalar(select(Gate.status).where(Gate.product_id == product.id, Gate.code == code))
    if passed == "passed":
        return None
    return f"{product.name} 의 {code} 게이트를 통과해야 {TRACK_LABELS[track]} 트랙 작업을 시작할 수 있습니다"


def ensure_unlocked(db: Session, project_id: int) -> None:
    reason = blocked_reason(db, project_id)
    if reason:
        raise ValueError(reason)
