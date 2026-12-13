import type { ApplicationRead } from '../applications/types';

export interface VariablePair {
  key: string;
  value: string;
}

const imageMarker = '<填写镜像>';

export function sampleManifest(app: ApplicationRead) {
  if (app.target_type === 'docker_compose') {
    return `services:\n  ${app.slug}:\n    image: ${imageMarker}\n    ports:\n      - "8080:80"\n`;
  }
  return `apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${app.slug}
  namespace: ${app.namespace}
spec:
  replicas: 2
  selector:
    matchLabels:
      app: ${app.slug}
  template:
    metadata:
      labels:
        app: ${app.slug}
    spec:
      containers:
        - name: ${app.slug}
          image: ${imageMarker}
`;
}

export function prepareRelease(content: string, env: VariablePair[], secrets: VariablePair[], note: string) {
  if (!content.trim()) return { error: '请先填写部署清单。' };
  if (content.includes(imageMarker)) return { error: '请将示例中的镜像替换为实际镜像，并核对端口和资源配置。' };
  if (content.includes('[REDACTED]')) return { error: '清单中仍有 [REDACTED]，请移除脱敏占位符并通过密钥注入敏感值。' };
  const keys = new Set<string>();
  for (const group of [env, secrets]) {
    for (const { key } of group) {
      if (!/^[A-Za-z_][A-Za-z_0-9]*$/.test(key)) return { error: '请填写有效变量名，以字母或下划线开头，只包含字母、数字和下划线。' };
      if (keys.has(key)) return { error: `变量名 ${key} 重复，请检查环境变量和密钥。` };
      keys.add(key);
    }
  }
  return {
    payload: {
      artifact_content: content,
      env_vars: Object.fromEntries(env.map(({ key, value }) => [key, value])),
      secret_vars: Object.fromEntries(secrets.map(({ key, value }) => [key, value])),
      note,
    },
  };
}
