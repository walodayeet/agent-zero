import threading
from helpers import litellm_transport, server_startup


def test_opt_in_warm_scheduled_and_disabled_is_noop(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(litellm_transport, '_litellm', called.set)
    monkeypatch.delenv('A0_PRELOAD_LLM_SYNC', raising=False)
    server_startup._warm_llm_after_ready()
    assert not called.is_set()
    monkeypatch.setenv('A0_PRELOAD_LLM_SYNC', '1')
    monkeypatch.setenv('A0_PRELOAD_LLM_AFTER_BIND', '1')
    server_startup._warm_llm_after_ready()
    assert called.wait(5)


def test_concurrent_first_import_is_single_flight(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    calls = []
    obj = object()
    def load():
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return obj
    monkeypatch.setattr(litellm_transport, '_LITELLM_MODULE', None)
    monkeypatch.setattr(litellm_transport, '_import_litellm', load)
    results = []
    first = threading.Thread(target=lambda: results.append(litellm_transport._litellm()))
    second = threading.Thread(target=lambda: results.append(litellm_transport._litellm()))
    first.start()
    assert entered.wait(5)
    second.start()
    release.set()
    first.join(5); second.join(5)
    assert results == [obj, obj]
    assert calls == [1]
