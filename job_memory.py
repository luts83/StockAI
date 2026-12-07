"""작업이 끝난 뒤 프로세스에 남은 캐시를 놓고, Linux에서는 힙을 OS에 반환한다.

계산 결과는 이미 저장된 뒤에 호출한다. 작업 도중의 캐시는 건드리지 않는다.
macOS에는 malloc_trim이 없어서 캐시만 비운다.
"""

import gc
import sys


def release_heap() -> None:
    """참조가 끊긴 힙을 운영체제에 돌려준다. 캐시는 유지한다."""
    gc.collect()
    if sys.platform != "linux":
        return
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception as e:
        print(f"[memory] malloc_trim failed: {e}")


def release_job_memory() -> None:
    """주가 캐시를 비운 뒤 힙을 반환한다. 백필·시황·학습이 끝난 뒤에 호출."""
    try:
        from signal_eval import clear_price_cache

        clear_price_cache()
    except Exception as e:
        print(f"[memory] price cache clear failed: {e}")
    try:
        from signal_features import clear_feature_cache

        clear_feature_cache()
    except Exception as e:
        print(f"[memory] feature cache clear failed: {e}")
    release_heap()
    print("[memory] job caches released", flush=True)
