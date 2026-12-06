import js from '@eslint/js'
import globals from 'globals'
import react from 'eslint-plugin-react'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'

// SEC-015 (AUDIT_REPORT.md): stored / captured URLs must never reach an href or
// iframe src unchecked - "javascript:..." there runs in the dashboard with the
// user's session. Allowed: safeHref(...) (src/utils/safeUrl.js), plain string
// literals, `undefined`, and template literals that start with a fixed safe
// prefix ("/...", "https://...", "mailto:", "#").
const SAFE_URL_VALUE = [
  "CallExpression[callee.name='safeHref']",
  'Literal',
  "Identifier[name='undefined']",
  'JSXEmptyExpression',
  "TemplateLiteral[quasis.0.value.raw=/^(\\/|https?:\\/\\/|mailto:|tel:|#)/]",
].join(', ')
const UNSAFE_URL_RULES = [
  {
    selector: `JSXAttribute[name.name='href'] > JSXExpressionContainer > :not(${SAFE_URL_VALUE})`,
    message: 'Wrap dynamic hrefs in safeHref() from src/utils/safeUrl.js (blocks javascript:/data: links).',
  },
  {
    selector: `JSXOpeningElement[name.name='iframe'] > JSXAttribute[name.name='src'] > JSXExpressionContainer > :not(${SAFE_URL_VALUE})`,
    message: 'Wrap dynamic iframe src in safeHref() from src/utils/safeUrl.js.',
  },
]

export default [
  { ignores: ['dist'] },
  // Build/test tooling under scripts/ runs in Node, not the browser, so it
  // needs Node globals (process, console) rather than browser ones.
  {
    files: ['scripts/**/*.{js,mjs,jsx}'],
    languageOptions: {
      globals: { ...globals.node, ...globals.browser },
    },
  },
  {
    files: ['**/*.{js,jsx}'],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    settings: { react: { version: '18.3' } },
    plugins: {
      react,
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
    },
    rules: {
      ...js.configs.recommended.rules,
      ...react.configs.recommended.rules,
      ...react.configs['jsx-runtime'].rules,
      ...reactHooks.configs.recommended.rules,
      'no-unused-vars': 'warn',
      'react/prop-types': 'off',
      'react/no-unescaped-entities': 'off',
      'react/jsx-no-target-blank': 'off',
      'react/jsx-no-script-url': 'error',
      'no-restricted-syntax': ['error', ...UNSAFE_URL_RULES],
      'react-refresh/only-export-components': [
        'warn',
        { allowConstantExport: true },
      ],
    },
  },
]
