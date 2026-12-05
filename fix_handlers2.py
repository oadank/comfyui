import os

with open(r'C:\D\opt\comfyui\server.py', encoding='utf-8') as f:
    lines = f.readlines()

insert_at = None
for i, l in enumerate(lines):
    if 'def _handle_comfyui_workflow' in l:
        insert_at = i
        break

new_methods = '''    def _handle_openai_images(self, body):
        """OpenAI compatible image: POST /v1/images/generations"""
        import base64
        import urllib.request
        prompt = body.get('prompt', '')
        size = body.get('size', '1024x1024')
        model = (body.get('model') or '').lower()
        if 'agnes' in model:
            N5105 = 'http://100.110.110.12:8081/v1/images/generations'
            fwd = json.dumps({'model': model, 'prompt': prompt, 'size': size, 'n': 1}).encode()
            req = urllib.request.Request(N5105, data=fwd, headers={'Content-Type': 'application/json'}, method='POST')
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    self._send(200, json.loads(resp.read()))
            except urllib.error.HTTPError as e:
                self._send(e.code, json.loads(e.read().decode()) or {})
            except Exception as e:
                self._send(500, {'error': {'message': str(e)}})
            return
        try:
            parts = size.lower().split('x')
            w, h = int(parts[0]), int(parts[1])
        except Exception:
            w, h = 1024, 1024
        seed = body.get('seed') or int(time.time() * 1000) % (10 ** 8)
        tpl_map = {
            'qwen-image-2.1': 'QW_image2.1-\\u6587\\u751f\\u56fe.json',
            'qwen-image': 'QW_image2.1-\\u6587\\u751f\\u56fe.json',
            'krea2': 'Krea2 Turbo-\\u6587\\u751f\\u56fe.json',
            'krea2-turbo': 'Krea2 Turbo-\\u6587\\u751f\\u56fe.json',
            'z-image': 'Z-IMAGE\\u6587\\u751f\\u56fe.json',
        }
        tpl_name = tpl_map.get(model, 'Krea2 Turbo-\\u6587\\u751f\\u56fe.json')
        try:
            import template_engine
            ui, path = template_engine.load_template(tpl_name)
            if ui:
                params = {'prompt': prompt, 'width': w, 'height': h, 'seed': seed}
                result = template_engine.ui_to_api(ui, params=params, save_prefix='openai')
                api = result[0] if isinstance(result, tuple) else result
                if api:
                    fwd_body = json.dumps({'prompt': api, 'client_id': 'openai'}).encode()
                    req = urllib.request.Request(config.COMFY_URL + '/prompt', data=fwd_body, headers={'Content-Type': 'application/json'}, method='POST')
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        resp_data = json.loads(resp.read())
                    pid = resp_data.get('prompt_id', '')
                    img_item = generator.wait_output(pid, 'images')
                    if img_item:
                        run_dir = make_run_dir('img')
                        file_path = download_output(img_item, run_dir, 'openai')
                        if file_path and os.path.exists(file_path):
                            with open(file_path, 'rb') as f:
                                b64 = base64.b64encode(f.read()).decode()
                            self._send(200, {'created': int(time.time()), 'data': [{'b64_json': b64, 'revised_prompt': prompt}]})
                            return
            self._send(500, {'error': {'message': 'generation failed'}})
        except Exception as e:
            self._send(500, {'error': {'message': str(e)}})

    def _handle_generate(self, body):
        """Legacy generate: POST /generate"""
        tpl_name = body.get('template') or 'Krea2 Turbo-\\u6587\\u751f\\u56fe.json'
        self._generate_with_template(body, tpl_name)

'''

lines.insert(insert_at, new_methods)
with open(r'C:\D\opt\comfyui\server.py', 'w', encoding='utf-8') as f:
    f.writelines(lines)
print(f'inserted methods at line {insert_at}')
