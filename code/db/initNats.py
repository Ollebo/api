import asyncio
import os
import nats
from nats.errors import TimeoutError


EVENTS_MAX_AGE_SECONDS = 15 * 60
MODEL_STATUS_MAX_AGE_SECONDS = 15 * 60


async def main():
    nc = await nats.connect(os.getenv('NATS'))
    js = nc.jetstream()

    # `events.>` captures the split subjects: events.public.<id> and
    # events.private.<space_id>.<id>. Must stay a wildcard or publishes/reads
    # on the per-mission subjects have no bound stream and silently fail.
    try:
        await js.add_stream(
            name="events",
            subjects=["events.>"],
            max_age=EVENTS_MAX_AGE_SECONDS,
        )
    except Exception as e:
        print("add_stream events failed (may already exist): {}".format(e))

    try:
        await js.update_stream(
            name="events",
            subjects=["events.>"],
            max_age=EVENTS_MAX_AGE_SECONDS,
        )
    except Exception as e:
        print("update_stream events failed: {}".format(e))

    try:
        await js.add_stream(name="maps", subjects=["maps", "work"])
    except Exception as e:
        print("add_stream maps failed (may already exist): {}".format(e))

    # 3D models (epic Ollebo/ollebo-maps#22). The old `models` stream (subject
    # `models`, created by map-maker) stays as it is: its consumer has no
    # subject filter, so nothing new is added to it.
    #   model_jobs    work for the conversion workers, one subject per format
    #                 family (mesh, pointcloud, bim, cad, gis), and the jobs
    #                 that failed three times.
    #   model_status  status changes for open browsers. Short-lived: the
    #                 database holds the real state.
    #   annotation_events  notices that a measurement or note changed.
    for name, subjects, extra in (
        ("model_jobs", ["models.convert.*", "models.failed"], {}),
        ("model_status", ["models.status.>"], {"max_age": MODEL_STATUS_MAX_AGE_SECONDS}),
        # "Something changed" notices for open browsers; the annotations
        # themselves live in dw.
        ("annotation_events", ["annotations.changed.>"], {"max_age": MODEL_STATUS_MAX_AGE_SECONDS}),
    ):
        try:
            await js.add_stream(name=name, subjects=subjects, **extra)
        except Exception as e:
            print("add_stream {} failed (may already exist): {}".format(name, e))

    await nc.close()


if __name__ == '__main__':
    asyncio.run(main())
    print("Init nats ")
