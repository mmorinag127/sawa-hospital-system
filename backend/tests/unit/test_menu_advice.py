import pytest
from src.services.menu import gemini_review as ai


@pytest.mark.parametrize("row,kind,n,valid", [(0,"match",0,True),(0,"match",1,False),(0,"slot",-1,False),(1,"check",-1,False),(0,"check",-1,True)])
def test_bound_candidates(monkeypatch,row,kind,n,valid):
    review = {"issues":[{"source_name":"煮物","candidates":[{"name":"煮もの","id":"A","private":"secret"}]}],"master_diffs":[]}
    def model(body,event):
        assert "secret" not in str(body)
        return [{"row":row,"kind":kind,"candidate":n,"reason":"表記差"}],{}
    monkeypatch.setattr(ai,"generate_structured",model)
    if valid:
        assert ai.advise(review)[0]["candidate"] == ("A" if kind=="match" else None)
    else:
        with pytest.raises(ValueError):
            ai.advise(review)


def test_missing_or_unsafe(monkeypatch):
    for answers in ([],[{"row":0,"kind":"slot","candidate":-1,"reason":"区分差"}]):
        monkeypatch.setattr(ai,"generate_structured",lambda *_:(answers,{}))
        with pytest.raises(ValueError):
            ai.advise({"issues":[],"master_diffs":[{"field_diffs":[{"field":"qty_per_serving"}]}]})
