TASK_NOT_COMPLETED = 'TASK_NOT_COMPLETED'
# a task whose worker died before it ended; its row's error_message starts so (Task.was_lost)
LOST_TASK_MESSAGE = 'Lost: its worker ({}) stopped before the task ended, so it never finished.'
LOST_TASK_PREFIX = LOST_TASK_MESSAGE.split('(', maxsplit=1)[0]
EXPORT_TASK_NAMES = ('export_source', 'export_collection')
SEED_EXPANSION_TASK_NAME = 'seed_children_to_expansion'
# a message header: when it was sent, in epoch seconds (stamp_enqueued_at)
ENQUEUED_AT_HEADER = 'enqueued_at'
LATE_TASK_PREFIX = 'Late task:'
# a task not run again from a message that had already started (AsyncTask.refuse_stale_replay)
STALE_REPLAY_MESSAGE = (
    'Not run again: this task had already started, and was delivered again {} min after it was due, as when its '
    'worker stopped before it ended. Its work may be partly done. Queue it again to run it on the data as it is now.')
STALE_REPLAY_PREFIX = STALE_REPLAY_MESSAGE.split(':', maxsplit=1)[0] + ':'
UNMARKED_BUILD_REPLAY_MESSAGE = (
    'Not run again: this build had already started, and its expansion is no longer being built, so what was checked '
    'before it was sent no longer holds. Re-evaluate the expansion to build it now.')
