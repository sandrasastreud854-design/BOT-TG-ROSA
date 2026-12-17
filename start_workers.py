import asyncio
from multworker import main as multworker_main
from outreach_sender import outreach_loop


async def safe_run(name, func):
    while True:
        try:
            print(f"🚀 STARTING {name}", flush=True)
            await func()
        except Exception as e:
            print(f"❌ {name} CRASHED: {e}", flush=True)
            print(f"🔁 RESTARTING {name} IN 10 SEC", flush=True)
            await asyncio.sleep(10)


async def main():
    print("🔥 WORKERS PROCESS LAUNCHED (юзерботы отдельно)", flush=True)
    await asyncio.gather(
        safe_run("MULTWORKER", multworker_main),
        safe_run("OUTREACH", outreach_loop),
    )


if __name__ == "__main__":
    asyncio.run(main())
