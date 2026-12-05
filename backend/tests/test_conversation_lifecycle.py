"""AnalytIQ - Regression tests reproducing and verifying conversation lifecycle defects.

Verifies:
1. Reusing an existing session_id across turns does not create multiple sessions.
2. An analytical session correctly stores and retrieves multiple runs chronologically.
3. Accessing a session owned by another user or mismatched dataset is rejected.
4. Bounded conversation turns provide context for follow-up questions.
"""

import uuid

import pytest
from app.models.analysis_history import AnalysisSession
from app.models.dataset import Dataset
from app.models.user import User
from app.schemas.analysis import WorkflowAnalysisResponse
from app.services.history_service import history_service
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
async def test_session_lifecycle_multi_turn_reuse(db_session: AsyncSession):
    """Test that submitting multiple turns with the same session_id reuses the session."""
    user = User(
        id=uuid.uuid4(),
        email="session_user@example.com",
        password_hash="fake_hash",
        display_name="Session User",
    )
    dataset = Dataset(
        id=uuid.uuid4(),
        owner_id=user.id,
        name="Titanic Test",
        original_filename="titanic.csv",
        file_format="csv",
        file_size_bytes=1000,
        row_count=418,
        column_count=5,
        status="ready",
        storage_key="test/key",
    )
    db_session.add_all([user, dataset])
    await db_session.commit()

    # Turn 1: No session_id initially
    session1 = await history_service.get_or_create_session(
        db=db_session,
        user_id=user.id,
        dataset_id=dataset.id,
        session_id=None,
        initial_question="How many records are in this dataset?",
    )
    assert session1.id is not None
    assert session1.title == "How many records are in this dataset?"

    resp1 = WorkflowAnalysisResponse(
        request_id="req_turn_1",
        dataset_id=dataset.id,
        status="completed",
        question="How many records are in this dataset?",
        intent="aggregation",
        columns=[],
        rows=[[418]],
        returned_row_count=1,
    )
    await history_service.persist_run(db=db_session, session=session1, response=resp1)

    # Turn 2: Submitting subsequent question with existing session_id
    session2 = await history_service.get_or_create_session(
        db=db_session,
        user_id=user.id,
        dataset_id=dataset.id,
        session_id=session1.id,
        initial_question="How many records are in each passenger class?",
    )
    assert session2.id == session1.id, "Subsequent turn MUST reuse the authoritative session ID"

    resp2 = WorkflowAnalysisResponse(
        request_id="req_turn_2",
        dataset_id=dataset.id,
        status="completed",
        question="How many records are in each passenger class?",
        intent="aggregation",
        columns=[],
        rows=[[1, 107], [2, 93], [3, 218]],
        returned_row_count=3,
    )
    await history_service.persist_run(db=db_session, session=session2, response=resp2)

    # Turn 3: Third question with existing session_id
    session3 = await history_service.get_or_create_session(
        db=db_session,
        user_id=user.id,
        dataset_id=dataset.id,
        session_id=session1.id,
        initial_question="Compare survival rates by passenger class.",
    )
    assert session3.id == session1.id

    resp3 = WorkflowAnalysisResponse(
        request_id="req_turn_3",
        dataset_id=dataset.id,
        status="completed",
        question="Compare survival rates by passenger class.",
        intent="aggregation",
        columns=[],
        rows=[[1, 0.4673], [2, 0.3226], [3, 0.3303]],
        returned_row_count=3,
    )
    await history_service.persist_run(db=db_session, session=session3, response=resp3)

    # Verify session count for this user
    count_stmt = select(func.count(AnalysisSession.id)).where(AnalysisSession.user_id == user.id)
    count_res = await db_session.execute(count_stmt)
    total_sessions = count_res.scalar()
    assert total_sessions == 1, f"Expected exactly 1 session, found {total_sessions}"

    # Verify full session detail with chronological runs
    detail = await history_service.get_session(
        db=db_session, session_id=session1.id, user_id=user.id
    )
    assert detail is not None
    assert len(detail.runs) == 3
    assert [r.request_id for r in detail.runs] == ["req_turn_1", "req_turn_2", "req_turn_3"]
    assert detail.runs[0].question == "How many records are in this dataset?"
    assert detail.runs[1].question == "How many records are in each passenger class?"
    assert detail.runs[2].question == "Compare survival rates by passenger class."


@pytest.mark.asyncio
async def test_session_cross_user_and_dataset_security(db_session: AsyncSession):
    """Test that sessions reject mismatched users and datasets."""
    user1 = User(id=uuid.uuid4(), email="u1@example.com", password_hash="h", display_name="U1")
    user2 = User(id=uuid.uuid4(), email="u2@example.com", password_hash="h", display_name="U2")
    dataset1 = Dataset(
        id=uuid.uuid4(),
        owner_id=user1.id,
        name="D1",
        original_filename="d1.csv",
        file_format="csv",
        file_size_bytes=100,
        status="ready",
        storage_key="d1",
    )
    dataset2 = Dataset(
        id=uuid.uuid4(),
        owner_id=user1.id,
        name="D2",
        original_filename="d2.csv",
        file_format="csv",
        file_size_bytes=100,
        status="ready",
        storage_key="d2",
    )
    db_session.add_all([user1, user2, dataset1, dataset2])
    await db_session.commit()

    # User 1 creates session on D1
    sess = await history_service.get_or_create_session(
        db=db_session, user_id=user1.id, dataset_id=dataset1.id, initial_question="Q1"
    )

    # User 2 attempts to access User 1's session ID -> returns None
    target = await history_service.get_session(db=db_session, session_id=sess.id, user_id=user2.id)
    assert target is None, "Cross-user session access must return None"

    # User 1 attempts to use sess.id with different dataset D2 -> Must raise ValueError
    with pytest.raises(ValueError, match="belongs to dataset"):
        await history_service.get_or_create_session(
            db=db_session,
            user_id=user1.id,
            dataset_id=dataset2.id,
            session_id=sess.id,
            initial_question="Q2",
        )
