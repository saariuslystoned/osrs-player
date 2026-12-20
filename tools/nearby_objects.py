"""Find placed game objects near a world tile in the lane 2 OpenRS2 build-243 cache."""
import argparse
import json
import sys
from pathlib import Path


def find_objects(client, configs, maps, x, y, plane, radius, names):
    definitions, errors = configs.load_archive2_group(
        client, client.fetch_reference_table(configs.ARCHIVE_CONFIGS), configs.GROUP_LOC)
    reference = client.fetch_reference_table(maps.ARCHIVE_MAPS)
    objects = []
    for rx in range((x - radius) // 64, (x + radius) // 64 + 1):
        for ry in range((y - radius) // 64, (y + radius) // 64 + 1):
            _, locations, metadata = maps.fetch_region_data(client, reference, rx, ry)
            if not metadata.get('locs_decoded'):
                raise ValueError(f'Location data unavailable for region {rx},{ry}')
            for loc in locations:
                wx, wy = rx * 64 + loc.x, ry * 64 + loc.y
                distance = max(abs(wx - x), abs(wy - y))
                if loc.plane != plane or distance > radius:
                    continue
                if loc.loc_id in errors:
                    raise ValueError(f'Config decoder could not read object {loc.loc_id}')
                obj = definitions[loc.loc_id]
                if obj.name.casefold() in names:
                    objects.append({'name': obj.name, 'id': loc.loc_id,
                                    'x': wx, 'y': wy, 'plane': plane,
                                    'actions': [action for action in obj.actions if action],
                                    'tile_distance': distance})
    return sorted(objects, key=lambda obj: (obj['tile_distance'], obj['x'], obj['y'], obj['id']))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('x', type=int)
    parser.add_argument('y', type=int)
    parser.add_argument('names', nargs='+', help='Exact object names, case insensitive')
    parser.add_argument('--radius', type=int, default=8, help='Square search radius in tiles')
    parser.add_argument('--plane', type=int, choices=range(4), default=0)
    parser.add_argument('--decoder-dir', type=Path, default=Path.home() /
                        'Developer/side-quests/freerunescape-20261126/openrs2-decode')
    args = parser.parse_args()
    if args.radius < 0:
        parser.error('The radius must be nonnegative.')
    sys.path.insert(0, str(args.decoder_dir))
    import config_decoder
    import map_decoder
    import openrs2_io

    try:
        objects = find_objects(openrs2_io.OpenRS2Client(cache_id=2777), config_decoder,
                               map_decoder, args.x, args.y, args.plane, args.radius,
                               {name.casefold() for name in args.names})
        print(json.dumps({'cache': 2777, 'build': 243, 'objects': objects}, indent=2))
    except (ValueError, KeyError) as exc:
        if args.x >= 6400 or 'Location data unavailable' in str(exc) or 'Missing' in str(exc):
            print(json.dumps({
                'instanced': True,
                'objects': [],
                'hint': 'Use terminal entities --name ... in instanced areas',
                'detail': str(exc),
            }, indent=2))
        else:
            raise
