"""
main assistant entry point
"""

import torch  # pre-import torch to avoid getting DLL collision error with PyQt6

import asyncio
import logging
import sys
import threading

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication

from audio.orchestrator import AudioSpeechPipeline
from core.config import load_config
from core.event_bus import EventBus
from core.logging_setup import config_logging
from ui.main_window import MainWindow
from ui.bridge import PyQtEventBridge

logger = logging.getLogger("assistant.main")


class SafetyBridge(QObject):
    """Bridges synchronous safety propts in background threads to asynchronous PyQt dialogs on the main thread"""


async def run_pipeline(pipeline: AudioSpeechPipeline) -> None:
    """Async worker entry point: run the concurrent streaming voice pipeline.

    Spawns the continuous VAD and STT worker loops as independent tasks and
    consumes finalized conversation turns. On shutdown, the worker tasks are
    cancelled and the microphone stream is stopped cleanly.
    """
    await pipeline.start()

    workers = [
        asyncio.create_task(pipeline.vad_worker_loop(), name="vad-worker"),
        asyncio.create_task(pipeline.stt_worker_loop(), name="stt-worker"),
    ]

    try:
        # Turn consumer loop: aggregate multi-segment turns and dispatch them.
        while pipeline._is_running:
            turn = await pipeline.get_next_complete_turn()
            if turn and turn.strip():
                await pipeline.process_utterance(turn)
    except asyncio.CancelledError:
        logger.info("Background voice pipeline task cancelled")
    except Exception as e:
        logger.exception("Error in background voice pipeline: %s", e)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        await pipeline.stop_listening()


def start_async_loop(loop: asyncio.AbstractEventLoop, pipeline: AudioSpeechPipeline):
    """Entry point for background worker thread"""
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(run_pipeline(pipeline))
    except Exception as e:
        logger.error("Async worker thread encountered error: %s", e)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            if pending:
                for task in pending:
                    task.cancel()
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception as e:
            logger.error("Error during asyncio loop shutdown: %s", e)
        finally:
            loop.close()


def main():
    # app instance
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)  # minimize window when closed

    # load config file
    config = load_config("config/default.yaml")
    config_logging(config.log_level, str(config.raw.get("logging").get("file")))
    logger.info("=== Starting %s v%s (%s) ===", config.app_name, config.version, config.codename)

    # <----------loadup the important things first---------->
    # 1. Initialize EventBus
    # 2. Audio Pipeline Orchestrator instantiation
    # 3. Initialize PyQt Event Bridge
    # 4. Setup Main Window Instance

    # initializing eventbus
    event_bus = EventBus()

    # background async loop instanced
    bg_loop = asyncio.new_event_loop()

    # audio pipeline orchestrator
    speech_cfg = config.raw.get("speech")
    pipeline = AudioSpeechPipeline(
        event_bus=event_bus,
        speech_cfg=speech_cfg
    )

    # setup event bridge
    event_bridge = PyQtEventBridge(event_bus)

    # window setup and show
    window = MainWindow(
        event_bridge,
        audio_capture=pipeline.capture,
        title=f"{config.app_name} v{config.version}"
    )
    window.show()  # display window
    # <----------END---------->


    # <----------Starting background worker thread and PyQt eventloop---------->
    # start background worker thread to run asyncio event loop
    bg_thread = threading.Thread(
        target=start_async_loop,
        args=(bg_loop, pipeline),
        daemon=True
    )
    bg_thread.start()
    logger.info("Background threaded voice loop started successfully")

    # Start PyQt eventloop
    exit_code = app.exec()
    # <----------END---------->


    # <----------Safely cleaning up and shutting down the assistant---------->
    # cleanup on exit
    logger.info("=== Shutting Down App ===")
    event_bridge._unsubscribe_all()  # unsubscribe all events

    # cancel all tasks in the background loop thread-safely
    def cancel_tasks():
        for task in asyncio.all_tasks(bg_loop):
            task.cancel()

    bg_loop.call_soon_threadsafe(cancel_tasks)
    bg_thread.join(timeout=3)
    logger.info("Main loop terminated, exiting")
    sys.exit(exit_code)
    # <----------END---------->


if __name__ == "__main__":
    main()
