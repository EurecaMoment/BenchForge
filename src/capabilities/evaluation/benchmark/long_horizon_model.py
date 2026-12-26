"""Drive retained skills with the same public state available to interactive callers."""
import json

from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode
from capabilities.dataset_authoring.retained_records import freeze_record


def run(native, contract, content, inputs, request):
    episode = LongHorizonEpisode(native)
    while True:
        public = episode.public_state()
        if public['state'] != 'awaiting_action':
            break
        feedback = dict(public['observation'])
        image = feedback.pop('image_png_base64')
        index = feedback['decision_index']
        actions = set(feedback['available_skills'])
        available = [action for action in contract['actions'] if action['action'] in actions]
        dialogue = [{'type': 'text', 'text': json.dumps({
            'available_skills': available, 'decision': index, 'decision_budget': contract['max_actions'],
            'observation': feedback,
        }, ensure_ascii=False) + '\nReturn one JSON object with action (a skill ID) and optional memory (your updated concise notes).'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + image}}]
        step_inputs = [*inputs, {'representation': 'image', 'source': 'native_feedback',
                                 'physics_tick': feedback['physics_tick'],
                                 'state_version': feedback['state_version']}]
        episode.run_skill(None, lambda path: request([*content, *dialogue], step_inputs, path), index=index)

    freeze_record(episode.root / 'task-outcome.json', episode.outcome({}))
    prompt = [{'type': 'text', 'text': json.dumps({
        'questions': public['questions'],
        'your_memory': public['observation']['your_memory'],
    }, ensure_ascii=False) + '\nReturn a JSON object mapping question IDs to answers matching each answer_schema exactly. Use the listed public IDs for rooms, objects and skills.'}]
    outcome = episode.answer_with(lambda path: request([*content, *prompt], inputs, path, allow_empty=True))
    native.finish(terminal=True)
    return outcome
