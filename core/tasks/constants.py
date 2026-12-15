TASK_NOT_COMPLETED = 'TASK_NOT_COMPLETED'
# a task whose worker died before it ended; its row's error_message starts so (Task.was_lost)
LOST_TASK_MESSAGE = 'Lost: its worker ({}) stopped before the task ended, so it never finished.'
LOST_TASK_PREFIX = LOST_TASK_MESSAGE.split('(', maxsplit=1)[0]
EXPORT_TASK_NAMES = ('export_source', 'export_collection')
SEED_EXPANSION_TASK_NAME = 'seed_children_to_expansion'
