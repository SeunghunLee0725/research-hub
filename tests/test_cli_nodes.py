"""허브 머신은 작업을 돌리지 않는다(2026-12-08): 노드를 끄고 프로젝트를 다른 노드로 옮기는 명령."""
from hub import cli
from hub.db.models import Node, Project, Step, Task


def _node(db, name):
    db.add(Node(name=name, labels=["gpu"], token_hash=f"h-{name}"))
    db.commit()
    return db.query(Node).filter_by(name=name).one()


def _project(db, slug, node):
    db.add(Project(slug=slug, name=slug, workdir="/w", node_selector=[f"node:{node}"]))
    db.commit()
    return db.query(Project).filter_by(slug=slug).one()


def test_disable_node(db, settings, capsys):
    _node(db, "spark-dbb1")
    assert cli.main(["disable-node", "spark-dbb1"], settings) == 0
    db.expire_all()
    assert db.query(Node).one().disabled is True


def test_disable_node_refuses_while_a_step_is_running_there(db, settings, capsys):
    node = _node(db, "spark-dbb1")
    project = _project(db, "p", "spark-dbb1")
    task = Task(project_id=project.id, title="t", objective="o", status="running")
    db.add(task)
    db.commit()
    db.add(Step(task_id=task.id, seq=1, kind="run", model="none", status="running", node_id=node.id))
    db.commit()
    assert cli.main(["disable-node", "spark-dbb1"], settings) == 1
    assert "실행 중" in capsys.readouterr().err
    db.expire_all()
    assert db.query(Node).one().disabled is False


def test_disable_unknown_node(db, settings, capsys):
    assert cli.main(["disable-node", "nope"], settings) == 1


def test_enable_node(db, settings):
    node = _node(db, "spark-dbb1")
    node.disabled = True
    db.commit()
    assert cli.main(["enable-node", "spark-dbb1"], settings) == 0
    db.expire_all()
    assert db.query(Node).one().disabled is False


def test_pin_project_moves_it_to_another_node(db, settings, capsys):
    _node(db, "spark-dbb1")
    _node(db, "spark-2588")
    _project(db, "ambulance-aerosol-sweep", "spark-dbb1")
    assert cli.main(["pin-project", "ambulance-aerosol-sweep", "spark-2588"], settings) == 0
    db.expire_all()
    assert db.query(Project).one().node_selector == ["node:spark-2588"]


def test_pin_project_refuses_a_disabled_or_unknown_node(db, settings, capsys):
    node = _node(db, "spark-dbb1")
    node.disabled = True
    db.commit()
    _project(db, "p", "spark-dbb1")
    assert cli.main(["pin-project", "p", "spark-dbb1"], settings) == 1
    assert cli.main(["pin-project", "p", "nope"], settings) == 1
    assert cli.main(["pin-project", "missing", "spark-dbb1"], settings) == 1
