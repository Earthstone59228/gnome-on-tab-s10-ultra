#!/usr/bin/python3
"""Count actual playback routed to Speaker, excluding its two passive remap links."""
import json
import subprocess
import sys

def active(sinks,inputs):
    targets={s['index'] for s in sinks if s['name'] in ['bridge','media_audio','system_sounds']}
    count=0
    for stream in inputs:
        if stream['sink'] not in targets or stream.get('corked',True): continue
        props=stream.get('properties',{})
        if props.get('node.name') in ['output.media_audio','output.system_sounds'] and str(props.get('node.passive')).lower()=='true':
            continue
        count+=1
    return count

if __name__=='__main__':
    try:
        def query(kind):
            return json.loads(subprocess.check_output(['/usr/bin/pactl','-f','json','list',kind],timeout=3,text=True))
        print(active(query('sinks'),query('sink-inputs')))
    except (OSError,subprocess.SubprocessError,ValueError) as error:
        print('speaker demand query failed: '+str(error),file=sys.stderr)
        print(0)
