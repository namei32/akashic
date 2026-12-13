import js from "@eslint/js";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import reactYouMightNotNeedAnEffect from "eslint-plugin-react-you-might-not-need-an-effect";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["static/dashboard/*.js"] },
  js.configs.recommended,
  ...tseslint.configs.recommended,
  {
    files: ["frontend/plugins/**/src/**/*.{ts,tsx}", "packages/*/src/**/*.{ts,tsx}", "types/**/*.d.ts"],
    languageOptions: {
      ecmaVersion: 2021,
      globals: globals.browser,
    },
    plugins: {
      "react-hooks": reactHooks,
      "react-refresh": reactRefresh,
      "react-you-might-not-need-an-effect": reactYouMightNotNeedAnEffect,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      ...reactYouMightNotNeedAnEffect.configs.recommended.rules,
      "react-refresh/only-export-components": "off",
      "react-hooks/set-state-in-effect": "off",
      "@typescript-eslint/triple-slash-reference": "off",
      "@typescript-eslint/no-explicit-any": "error",
      "@typescript-eslint/no-unused-vars": ["error", { "ignoreRestSiblings": true, "argsIgnorePattern": "^_" }],
      // 项目未使用 React Compiler；关闭 react-hooks v7 的 React Compiler 专属规则，保留 classic hooks 检查。
      "react-hooks/refs": "off",
      "react-hooks/immutability": "off",
      "react-hooks/preserve-manual-memoization": "off",
      "react-hooks/use-memo": "off",
      "react-hooks/purity": "off",
    },
  },
  {
    files: ["frontend/plugins/akashic_clients/chat/src/components/ai-elements/**/*.{ts,tsx}"],
    rules: {
      "react-hooks/static-components": "off",
      "@typescript-eslint/no-unused-vars": "off",
    },
  },
);
