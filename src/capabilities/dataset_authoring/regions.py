def region_for(entity, zones):
    point = entity['current_center']
    hits = [zone['id'] for zone in zones if all(
        zone['bounds']['center'][i] - zone['bounds']['size'][i] / 2 <= point[i]
        < zone['bounds']['center'][i] + zone['bounds']['size'][i] / 2
        for i in range(2))]
    return hits[0] if len(hits) == 1 else None
