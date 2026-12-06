# Standalone: a sync handler (run in the default thread limiter) that calls
# from_thread.run(coro) where coro awaits run_in_threadpool(...) - as auth_router.login
# does with db_counters.bump. With N concurrent handlers == limiter size -> deadlock.
import anyio, time
from anyio import from_thread, to_thread
from starlette.concurrency import run_in_threadpool

def bump():
    time.sleep(0.01); return 1

async def check():
    return await run_in_threadpool(bump)

def handler():
    return from_thread.run(check)

async def main():
    to_thread.current_default_thread_limiter().total_tokens = 4  # 40 in production
    async def one():
        await run_in_threadpool(handler)
    with anyio.move_on_after(5) as scope:
        async with anyio.create_task_group() as tg:
            for _ in range(4):
                tg.start_soon(one)
    print("deadlocked (timed out after 5 s)" if scope.cancelled_caught else "completed")

anyio.run(main)
