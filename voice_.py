"""Speak requests to the selected browser or desktop agent.

Run python voice_.py for desktop, or python voice_.py browser for Chrome.
Run python voice_.py gmail for connected email tools.
Google transcribes recordings; Windows speaks replies.
"""

from random import choice
import re
import sys

from chexsa_engine.browser.agent_ import is_canvas_request, run_agent, run_auto_agent
from chexsa_engine.desktop.desktop_agent_ import run_desktop_agent
from chexsa_engine.browser.browser_ import close_browser
from plugins.gmail import run_gmail_agent

GREETING = "Hi Mashrafee, what can I do for you today?"
ACKNOWLEDGMENTS = (
    "On it.",
    "Sure.",
    "Working on it.",
    "Yes Mashrafee, I am working on it.",
)


# Windows reads the text aloud; this waits until speaking has finished.
def speak(text, cancel=None):
    from win32com.client import Dispatch

    if cancel is not None and cancel.is_set():
        return
    speaker = Dispatch("SAPI.SpVoice")
    if cancel is None:
        speaker.Speak(text, 16)  # Read literal text, including angle brackets.
        return

    # Async speech lets the app stop playback without freezing its window.
    speaker.Speak(text, 17)  # 16 reads plain text and 1 lets it run in the background.
    # WaitUntilDone also covers speech that is queued but hasn't started.
    while not speaker.WaitUntilDone(50):
        if cancel.is_set():
            speaker.Speak("", 3)  # Purge queued speech and stop the current reply.
            break


# Pick a short response without asking an AI model to generate one.
def acknowledge():
    text = choice(ACKNOWLEDGMENTS)
    speak(text)
    return text


# Return the words after the wake phrase; None means Chexsa was not addressed.
def get_request(text):
    match = re.match(r"^\s*hey[\s,]+chexsa\b[\s,.:;!?-]*(.*)$", text, re.IGNORECASE)
    return match.group(1).strip() if match else None


# Record one phrase, then ask Google to turn that recording into words.
def listen(recognizer, microphone, stop=None):
    """Record one phrase and skip transcription if Stop was pressed."""
    import speech_recognition as sr

    try:
        # The microphone is closed before transcription or speech playback starts.
        with microphone as source:
            audio = recognizer.listen(source, timeout=3, phrase_time_limit=12)
        if stop is not None and stop.is_set():
            raise InterruptedError("Recording cancelled.")
        return recognizer.recognize_google(audio).strip()
    except (sr.WaitTimeoutError, sr.UnknownValueError):
        return ""  # Silence or unclear speech is not a command.
    except sr.RequestError:
        raise RuntimeError("Speech recognition is unavailable. Check your internet connection.") from None


def open_microphone():
    """Set up the default microphone and explain common startup errors."""
    try:
        import speech_recognition as sr

        microphone = sr.Microphone()
    except (ImportError, AttributeError):
        raise RuntimeError('Install voice support: python -m pip install -e ".[voice]"') from None
    except OSError:
        raise RuntimeError("No usable microphone. Check the Windows input device and permissions.") from None

    recognizer = sr.Recognizer()
    recognizer.operation_timeout = 10
    try:
        with microphone as source:
            recognizer.adjust_for_ambient_noise(source, duration=0.5)
    except OSError:
        raise RuntimeError("Could not open the microphone. Check Windows microphone permissions.") from None
    return recognizer, microphone


# Listen for requests, pass them to the chosen agent, and speak its response.
def main(mode="desktop"):
    if mode not in ("desktop", "browser", "gmail", "auto"):
        print("Choose desktop, browser, gmail, or auto mode.")
        return
    # Reuse the same app or browser connection across spoken requests.
    state = {}
    browser, desktop = {}, {}
    try:
        recognizer, microphone = open_microphone()
        print(f"Chexsa voice - {mode} mode")
        print("Say Hey Chexsa. Press Ctrl+C to stop.")

        while True:
            request = get_request(listen(recognizer, microphone))
            if request is None:
                continue
            if not request:
                speak(GREETING)
                request = listen(recognizer, microphone)
                # Also accept a repeated wake phrase before the follow-up request.
                repeated = get_request(request)
                if repeated is not None:
                    request = repeated
            if not request:
                speak("I didn't catch that. Say Hey Chexsa to try again.")
                continue
            if request.rstrip(".!?").casefold() in ("stop", "exit", "quit", "goodbye"):
                speak("Goodbye, Mashrafee.")
                break
            acknowledge()
            print("You >", request)
            try:
                if mode == "gmail":
                    response = run_gmail_agent(request, state)
                elif mode == "auto":
                    response = run_auto_agent(request, state, browser, desktop)
                elif mode == "browser" or is_canvas_request(request, state):
                    response = run_agent(request, state)
                else:
                    response = run_desktop_agent(request, state)
            except KeyboardInterrupt:
                response = "Task cancelled."
            except RuntimeError as error:
                print("Chexsa >", error)
                response = "I couldn't finish that request. Check the terminal for details."
            except Exception:
                response = "I couldn't finish that request. Check your connection and the selected app."
            print("Chexsa >", response)
            speak(response)
    except KeyboardInterrupt:
        pass
    except (OSError, AttributeError):
        print("Could not use the microphone. Check your microphone and Windows microphone access.")
    except RuntimeError as error:
        print(error)
    except Exception:
        print("Voice stopped. Check that Windows speech and your audio device are available.")
    finally:
        # Disconnect Chrome on exit; leave desktop documents open.
        connection = (browser if mode == "auto" else state).get("playwright")
        if connection is not None:
            close_browser(connection)
        print("Voice stopped.")


def check_voice():
    """Open the default mic briefly and check Windows speech without going online."""
    open_microphone()
    speak("Chexsa voice check.")
    print("Microphone opened and Windows speech finished.")


# Choose the mode just like the terminal version.
if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        try:
            check_voice()
        except Exception as error:
            print(error if isinstance(error, RuntimeError) else "Windows speech could not finish.")
            sys.exit(1)
    else:
        main(sys.argv[1] if len(sys.argv) > 1 else "desktop")
