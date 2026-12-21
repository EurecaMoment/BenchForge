"""Drive the task graph with a model while keeping private world state server-side."""
import json

from capabilities.dataset_authoring.long_horizon import LongHorizonEpisode, public_questions
from capabilities.dataset_authoring.retained_records import read_record
from storage.files import write_json


def run(native, contract, content, inputs, request):
    episode = LongHorizonEpisode(native)
    cue = episode.graph['initial_cue']
    while True:
        records = episode.records()
        index = len(records) + 1
        current = native.initial()
        if episode.complete(records, current) and not episode.pending(index):
            break
        if episode.pending(index):
            episode.run_skill(None, None, index=index)
            continue
        observation = current['observation']
        actions = episode.available(records)
        available = [action for action in contract['actions'] if action['action'] in actions]
        last = records[-1] if records else None
        dialogue = [{'type': 'text', 'text': json.dumps({
            'available_skills': available, 'decision': index, 'decision_budget': contract['max_actions'],
            'previous_skill': last['skill'] if last else None,
            'previous_result': last['status'] if last else None,
            'blocked_reason': last.get('reason') if last else None,
            'observation': {key: value for key, value in observation.items() if key != 'image_png_base64'},
            'your_memory': last['memory'] if last else '',
            **({'initial_cue': cue} if not records else {}),
        }, ensure_ascii=False) + '\nReturn one JSON object with action (a skill ID) and optional memory (your updated concise notes).'}]
        dialogue.append({'type': 'image_url',
                         'image_url': {'url': 'data:image/png;base64,' + observation['image_png_base64']}})
        step_inputs = [*inputs, {'representation': 'image', 'source': 'native_feedback',
                                 'physics_tick': observation['physics_tick'],
                                 'state_version': observation['state_version']}]
        episode.run_skill(None, lambda path: request([*content, *dialogue], step_inputs, path), index=index)

    write_json(episode.root / 'task-outcome.json', episode.outcome({}))
    if (episode.root / 'answers.json').is_file():
        outcome = episode.outcome(read_record(episode.root / 'answers.json'))
        native.finish(terminal=True)
        return outcome
    questions = public_questions(episode.graph, native.declaration)
    prompt = [{'type': 'text', 'text': json.dumps({
        'questions': questions,
        'your_memory': records[-1]['memory'] if records else '',
    }, ensure_ascii=False) + '\nReturn a JSON object mapping question IDs to answers matching each answer_schema exactly. Use the listed public IDs for rooms, objects and skills.'}]
    answers = request([*content, *prompt], inputs, episode.root / 'model' / 'trajectory-questions')
    outcome = episode.seal(answers)
    native.finish(terminal=True)
    return outcome
