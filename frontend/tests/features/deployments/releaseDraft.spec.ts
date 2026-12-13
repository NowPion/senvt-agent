import { describe, expect, it } from 'vitest';
import { prepareRelease } from '../../../src/features/deployments/releaseDraft';

const content = 'services:\n  web:\n    image: service:v2\n';

describe('release draft safety', () => {
  it.each(['   ', 'services:\n  web:\n    image: <填写镜像>\n', 'environment:\n  PASSWORD: [REDACTED]'])('blocks incomplete manifests', (yaml) => {
    expect(prepareRelease(yaml, [], [], '')).toHaveProperty('error');
  });

  it('does not silently overwrite a normal variable with a secret or discard an invalid key', () => {
    const env = [{ key: 'TOKEN', value: 'test' }];
    expect(prepareRelease(content, env, [{ key: 'TOKEN', value: 'test2' }], '')).toHaveProperty('error');
    expect(prepareRelease(content, env, [{ key: '', value: 'test2' }], '')).toHaveProperty('error');
  });

  it('preserves empty and whitespace-sensitive values in their respective channels', () => {
    const draft = prepareRelease(content, [{ key: 'FLAG', value: '' }], [{ key: 'TOKEN', value: ' value ' }], '更新');
    expect(draft).toEqual({ payload: {
      artifact_content: content, env_vars: { FLAG: '' }, secret_vars: { TOKEN: ' value ' }, note: '更新',
    } });
  });
});
