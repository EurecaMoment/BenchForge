"""Graph truth and equivalent-path scoring, including unreachable goals."""
import heapq
import math
from capabilities.dataset_authoring.spatial.task_generators.geometry import result


# Convert the scene graph into an adjacency list, filterable by passable width, open/closed status, and avoidance nodes.
def adjacency(graph, feasible=False, avoid=()):
    adj={n:[] for n in graph['nodes'] if n not in avoid}
    for e in graph['edges']:
        if e['a'] not in adj or e['b'] not in adj:continue
        if feasible and (not e['open'] or e['width']<graph['body_width']):continue
        adj[e['a']].append((e['b'],e['cost']))
        if not graph['directed']:adj[e['b']].append((e['a'],e['cost']))
    return adj


# Search for the lowest-cost path on the filtered graph; return two null values if the target is unreachable.
def shortest(graph,start=None,goal=None,feasible=True,avoid=()):
    start=start or graph['start'];goal=goal or graph['goal'];adj=adjacency(graph,feasible,avoid)
    if start not in adj or goal not in adj:return None,None
    queue=[(0,[start])];best={start:0}
    while queue:
        cost,path=heapq.heappop(queue);node=path[-1]
        if node==goal:return path,cost
        if cost>best[node]:continue
        for n,weight in adj[node]:
            candidate=cost+weight
            if candidate<best.get(n,math.inf):
                best[n]=candidate;heapq.heappush(queue,(candidate,path+[n]))
    return None,None


# Validate that all edges in the path are legal and accumulate the minimum edge cost, returning null for illegal paths.
def path_cost(graph,path,feasible=True):
    if not isinstance(path,list) or not path:return None
    adj=adjacency(graph,feasible);total=0
    for a,b in zip(path,path[1:]):
        candidates=[weight for n,weight in adj.get(a,[]) if n==b]
        if not candidates:return None
        total+=min(candidates)
    return total


# Traverse nodes reachable from a specified start node, optionally using only traversable edges.
def reachable(graph,start,feasible=False):
    adj=adjacency(graph,feasible);seen=set();todo=[start]
    while todo:
        node=todo.pop()
        if node in seen:continue
        seen.add(node);todo.extend(n for n,_ in adj[node])
    return sorted(seen)


# Generate mapping or path planning tasks based on graph structure, traversability conditions, and local access observations.
def task(scene, nid, op, *, evidence_variant=None):
    g=scene['graph'];start,goal=g['start'],g['goal'];adj=adjacency(g);route,cost=shortest(g)
    edge_list=sorted([e['a'],e['b']] for e in g['edges'])
    inputs={'directed':g['directed'],'start':start,'goal':goal,'body_width':g['body_width'],'budget':g['budget']}
    if nid=='N17':
        # Distributed local observations are provided separately. Never supply
        # the already integrated graph as this capability's input.
        inputs['visits']=[{'node':node,'outgoing':[{'to':n,'cost':c} for n,c in adj[node]]} for node in reversed(g['nodes'])]
        components=[];remaining=set(g['nodes'])
        while remaining:
            group=reachable(g,min(remaining));components.append(group);remaining-=set(group)
        plain_route,plain_cost=shortest(g,feasible=False)
        values={'edges':('Integrate visits and return directed pairs (undirected edges once in sorted order).',edge_list),
          'adjacency':('Return {node: sorted neighboring IDs} from the visits.',{n:sorted(v for v,_ in links) for n,links in adj.items()}),
          'neighbors':(f'Which nodes are directly reachable from {start}?',sorted(n for n,_ in adj[start])),
          'degree':(f'How many outgoing neighbors does {start} have?',len(adj[start])),
          'components':('Return reachability groups by repeatedly taking the lowest unseen node and all nodes it can reach.',components),
          'reachable':(f'Give all nodes reachable from {start}, including itself.',reachable(g,start)),
          'shortest_cost':('What is minimum start-goal cost, ignoring body width? null if unreachable.',plain_cost),
          'cycle':('Does the integrated graph contain a directed cycle, or an undirected cycle for undirected input?',has_cycle(g)),
          'has_edge':(f'Is there a direct edge from {start} to {goal}?',any(n==goal for n,_ in adj[start])),
          'missing_link':(f'Which nodes other than {start} have no outgoing edge from {start}?',sorted(set(g['nodes'])-{start}-{n for n,_ in adj[start]})),
          'route':('Return minimum-cost start-goal route, ignoring body width; null if unreachable.',plain_route),
          'integrated_map':('Return integrated weighted adjacency {node:[[neighbor,cost],...]}, sorting neighbors.',{n:sorted([v,c] for v,c in links) for n,links in adj.items()})}
        text,answer=values[op]
        return result(text,answer,'path' if op=='route' else 'exact',inputs=inputs,
                      path_rule={'feasible':False,'start':start,'goal':goal,'optimal_cost':plain_cost} if op=='route' else None)
    inputs['map']=g
    blocked=[[e['a'],e['b']] for e in g['edges'] if not e['open'] or e['width']<g['body_width']]
    plain_cost=shortest(g,feasible=False)[1]
    rules={'feasible':True,'start':start,'goal':goal,'optimal_cost':cost}
    values={'route':('Return a shortest feasible route; null if no route exists.',route),
        'cost':('Return minimum feasible route cost; null if unreachable.',cost),
        'reachable':('Is the goal reachable by this body?',route is not None),
        'blocked_edges':('List blocked or too-narrow edges as sorted endpoint pairs.',sorted(blocked)),
        'detour':('Return feasible minimum cost minus unconstrained minimum cost; null if either is unreachable.',cost-plain_cost if cost is not None and plain_cost is not None else None),
        'feasible_subgraph':('List all traversable edges as sorted endpoint pairs.',sorted([e['a'],e['b']] for e in g['edges'] if e['open'] and e['width']>=g['body_width']))}
    if op == 'route':
        if evidence_variant == 'local_visits':
            inputs.pop('map')
            visits = {node: [] for node in g['nodes']}
            for edge in g['edges']:
                attributes = {key: edge[key] for key in ('cost', 'width', 'open')}
                visits[edge['a']].append({'to': edge['b'], **attributes})
                if not g['directed']:
                    visits[edge['b']].append({'to': edge['a'], **attributes})
            inputs['visits'] = [{'node': node, 'outgoing': edges} for node, edges in visits.items()]
            values[op] = ('Integrate these local visits, account for body width and open doors, '
                          'and return a minimum-cost feasible start-goal path, or null.', route)
        elif evidence_variant != 'integrated_map':
            raise ValueError('Select a registered route observation variant')
    elif op=='waypoint':
        a,ca=shortest(g,goal=g['waypoint']);b,cb=shortest(g,start=g['waypoint'])
        answer=a+b[1:] if a is not None and b is not None else None
        rules.update(waypoint=g['waypoint'],optimal_cost=ca+cb if answer else None)
        values[op]=(f'Return a minimum feasible route via {g["waypoint"]}, or null.',answer)
    elif op=='avoid_node':
        # Endpoint roles vary by seed. Excluding an endpoint makes the answer
        # independent of every edge, even when a valid bypass is available.
        avoid = next(node for node in g['nodes'] if node not in (start, goal))
        answer, c = shortest(g, avoid=[avoid])
        rules.update(avoid=[avoid], optimal_cost=c)
        values[op]=(f'Return minimum feasible route avoiding {avoid}, or null.',answer)
    elif op=='budget_route':
        values[op]=('Return a shortest feasible route only if cost fits the given budget; otherwise null.',route if cost is not None and cost<=g['budget'] else None)
        rules['budget']=g['budget']
    elif op=='reverse_route':
        answer,c=shortest(g,start=goal,goal=start);rules.update(start=goal,goal=start,optimal_cost=c)
        values[op]=('Return shortest feasible route from goal back to start, or null.',answer)
    elif op=='replan':
        modified = {**g,'edges':[dict(e) for e in g['edges']]}
        # A replan item needs a feasible detour with a strictly larger cost.
        if route is not None:
            for a,b in zip(route,route[1:]):
                edge = next(e for e in modified['edges']
                            if e['a']==a and e['b']==b or not g['directed'] and e['a']==b and e['b']==a)
                edge['open'] = False
                answer,c = shortest(modified)
                if c is not None and c > cost:
                    break
                edge['open'] = True
            else:
                answer = None
        else:
            answer = None
        if answer is None:
            # Add a two-leg bypass to sparse or disconnected maps. The observed
            # closed shortcut is cheaper than either open leg.
            middle = next(node for node in g['nodes'] if node not in (start,goal))
            for a,b,weight,opened in [(start,middle,2,True),(middle,goal,2,True),(start,goal,0.5,False)]:
                modified['edges'] = [e for e in modified['edges'] if not (
                    (e['a'],e['b'])==(a,b) or not g['directed'] and (e['a'],e['b'])==(b,a))]
                modified['edges'].append({'a':a,'b':b,'cost':weight,'width':g['body_width'],'open':opened})
            edge = modified['edges'][-1]
            answer,c = shortest(modified)
        inputs['closure'] = [edge['a'],edge['b']]
        inputs['map']=modified;rules.update(optimal_cost=c)
        values[op]=('The map includes an observed closed edge. Replan a minimum feasible route.',answer)
    text,answer=values[op]
    kind='path' if op in ['route','waypoint','avoid_node','budget_route','reverse_route','replan'] else 'exact'
    return result(text,answer,kind,inputs=inputs,path_rule=rules if kind=='path' else None)


# Determine if a directed or undirected graph contains cycles via depth-first traversal.
def has_cycle(g):
    adj=adjacency(g);visited=set();active=set()
    # Maintain visited sets and recursion stacks to detect back edges, skipping parent node edges in undirected graphs.
    def visit(node,parent=None):
        visited.add(node);active.add(node)
        for other,_ in adj[node]:
            if not g['directed'] and other==parent:continue
            if other in active:return True
            if other not in visited and visit(other,node):return True
        active.remove(node);return False
    return any(n not in visited and visit(n) for n in g['nodes'])
