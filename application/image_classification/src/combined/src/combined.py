"""\
This is a combination of a publisher and subscriber,
modeling handling ML workload on the endpoint itself.
"""

import os
import time
import multiprocessing
import json
import math


def _line(text):
    """Keep the two children from interleaving one native result line on Linux."""
    raw = (text + "\n").encode()
    if len(raw) > 4096 or os.write(1, raw) != len(raw):
        raise RuntimeError("Local workload output line was oversized or incomplete")


def generate(queue, frequency, duration):
    """Generate data to be processed

    Args:
        queue (object): Multiprocessing queue
    """
    from PIL import Image  # pylint: disable=import-outside-toplevel

    _line("Start generating")
    sec_per_frame = 1 / frequency
    max_images = frequency * duration

    # Loop over the dataset of 60 images
    files = []
    for file in os.listdir("images"):
        if file.endswith(".JPEG"):
            files.append(file)

    if not files:
        raise ValueError("No selected JPEG images available")
    for i in range(max_images):
        start_time = time.time_ns()
        image = Image.open("images/" + files[i % len(files)])
        queue.put([start_time, image, i, files[i % len(files)]])

        # Try to keep a frame rate of X
        sec_frame = time.time_ns() - start_time
        sec_frame = float(sec_frame) / 10**9

        if sec_frame < sec_per_frame:
            # Wait until next frame should happen
            frame = 0.1 * (sec_per_frame - sec_frame)
            while sec_frame < sec_per_frame:
                time.sleep(frame)
                sec_frame = float(time.time_ns() - start_time) / 10**9
        else:
            _line("Can't keep up with %f seconds per frame: Took %f" % (sec_per_frame, sec_frame))
    queue.put(None)


def process(queue, cpu_threads, processed):
    """Process generated data

    Args:
        queue (object): Multiprocessing queue
    """
    import numpy as np  # pylint: disable=import-outside-toplevel
    # pylint: disable-next=import-error,import-outside-toplevel
    from ai_edge_litert import interpreter as tflite

    # One interpreter is constructed and allocated for the entire finite child.
    with open("labels.txt", "r", encoding="utf-8") as f:
        labels = [line.strip() for line in f.readlines()]

    # Load the model
    interpreter = tflite.Interpreter(model_path="model.tflite", num_threads=cpu_threads)
    interpreter.allocate_tensors()

    # Get model input details and resize image
    input_details = interpreter.get_input_details()
    floating_model = input_details[0]["dtype"] == np.float32

    iw = input_details[0]["shape"][2]
    ih = input_details[0]["shape"][1]

    while True:
        # Get item from queue
        item = queue.get(block=True)
        if item is None:
            return
        start_process_time = time.time_ns()
        start_time = item[0]
        image = item[1]

        # Resize image and prepare data/model
        image = image.resize((iw, ih)).convert(mode="RGB")
        input_data = np.expand_dims(image, axis=0)

        if floating_model:
            input_data = (np.float32(input_data) - 127.5) / 127.5

        interpreter.set_tensor(input_details[0]["index"], input_data)

        # Do inference, parse and print output
        interpreter.invoke()

        output_details = interpreter.get_output_details()
        output_data = interpreter.get_tensor(output_details[0]["index"])
        results = np.squeeze(output_data)

        top_k = results.argsort()[-5:][::-1]
        predictions = []
        for i in top_k:
            score = float(results[i]) if floating_model else float(results[i] / 255.0)
            _line("\t{:08.6f} - {}".format(score, labels[i]))
            predictions.append({"index": int(i), "score": score, "label": labels[i]})

        # Time it took
        now = time.time_ns()
        if now < start_process_time or now < start_time:
            raise ValueError("Local wall clock moved backwards during a sample")
        _line("Preparation, preprocessing and processing (ns): %i" % (now - start_process_time))
        _line("Latency (ns): %i" % (now - start_time))
        _line("LOCAL_RESULT " + json.dumps({
            "sequence": item[2], "sample": item[3], "predictions": predictions,
            "generated_ns": start_time, "processing_started_ns": start_process_time,
            "completed_ns": now, "clock": "time.time_ns", "scope": "same_guest_processes",
        }, sort_keys=True, allow_nan=False))
        processed.value += 1


def run_pipeline(frequency, duration, cpu_threads, *, producer=generate, consumer=process,
                 start_delay=3, timeout=None):
    """Drain finite FIFO work; fail and reap both owned children on either failure."""
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 1
           for value in (frequency, duration, cpu_threads)):
        raise ValueError("Frequency, duration and CPU threads must be positive integers")
    budget = duration + 180 if timeout is None else timeout
    if (any(not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) for value in (start_delay, budget))
        or start_delay < 0 or budget <= 0):
        raise ValueError("Local startup delay and completion budget must be finite")
    queue = multiprocessing.Queue()
    processed = multiprocessing.Value('q', 0)
    worker = multiprocessing.Process(target=consumer, args=(queue, cpu_threads, processed),
                                     name="local-inference")
    generator = multiprocessing.Process(target=producer, args=(queue, frequency, duration),
                                        name="local-generation")
    children = (worker, generator)
    deadline = time.monotonic() + budget
    failure = None
    try:
        worker.start()
        time.sleep(min(start_delay, max(0, deadline - time.monotonic())))
        if worker.exitcode is not None:
            raise RuntimeError(f"Local child {worker.name} exited {worker.exitcode}")
        generator.start()
        while True:
            for child in children:
                if child.exitcode not in (None, 0):
                    raise RuntimeError(f"Local child {child.name} exited {child.exitcode}")
            if all(child.exitcode == 0 for child in children):
                break
            if time.monotonic() >= deadline:
                raise TimeoutError("Local generation/inference completion timed out")
            time.sleep(0.05)
        if processed.value != frequency * duration:
            raise RuntimeError("Local processed count differs from finite generated demand")
        return processed.value
    except BaseException as error:
        failure = error
        raise
    finally:
        errors = []
        for child in children:
            try:
                if child.pid is not None:
                    if child.is_alive():
                        child.terminate()
                    child.join(timeout=5)
                    if child.is_alive():
                        child.kill()
                        child.join(timeout=5)
                    if child.is_alive():
                        raise RuntimeError(f"Local child {child.name} remains alive")
            except Exception as error:  # Attempt cleanup of both children independently.
                errors.append(str(error))
        try:
            queue.cancel_join_thread()
            queue.close()
        except Exception as error:
            errors.append(str(error))
        if errors:
            if failure is not None:
                failure.add_note("Local child cleanup failed: " + "; ".join(errors))
            else:
                raise RuntimeError("Local child cleanup failed: " + "; ".join(errors))


def main():
    """Read the retained component interface and report only actual completed work."""
    count = run_pipeline(int(os.environ["FREQUENCY"]), int(os.environ.get("DURATION", "300")),
                         int(os.environ["CPU_THREADS"]))
    _line("Finished, processed %i images" % count)


if __name__ == "__main__":
    main()
