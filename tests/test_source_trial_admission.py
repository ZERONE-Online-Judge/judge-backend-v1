import pytest
from sqlalchemy import select,func
from app.orm_models import SubmissionRow
from app.services.errors import AppError
from tests.test_verification_agent import agent_context,queued
from tests.test_verification_ai import context

def test_ai_trial_checks_common_source_invariant_before_insert(agent_context,monkeypatch):
    from app import source_limits
    from app.services import verification_agent_tools as caps
    c=agent_context;_,row,ctx,state=queued(c)
    files=caps.make_manifest(ctx,row.evidence,state['references'])
    def reject(_):raise AppError(422,'shared_source_gate','Synthetic shared gate rejection')
    monkeypatch.setattr(source_limits,'require_source_size',reject)
    with c['sessions']()as db:before=db.scalar(select(func.count()).select_from(SubmissionRow))
    with pytest.raises(AppError,match='Synthetic shared gate rejection'):
        caps.run_code(row,state,files,ctx,'original',[])
    with c['sessions']()as db:assert db.scalar(select(func.count()).select_from(SubmissionRow))==before
