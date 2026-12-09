// Small icons so people can see at a glance what something is: brand logos for GitHub, GitHub
// Actions, Docker and Kubernetes (paths from simple-icons, CC0), and a tile per AWS service in that
// service's AWS category color, with a simple glyph we drew (AWS doesn't license its own icons for
// this). Every icon is decorative: the text next to it says the same thing.
import type { ReactNode } from "react";

const BRANDS = {
  github: { color: "#181717", d: "M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12" },
  githubactions: { color: "#2088FF", d: "M10.984 13.836a.5.5 0 0 1-.353-.146l-.745-.743a.5.5 0 1 1 .706-.708l.392.391 1.181-1.18a.5.5 0 0 1 .708.707l-1.535 1.533a.504.504 0 0 1-.354.146zm9.353-.147l1.534-1.532a.5.5 0 0 0-.707-.707l-1.181 1.18-.392-.391a.5.5 0 1 0-.706.708l.746.743a.497.497 0 0 0 .706-.001zM4.527 7.452l2.557-1.585A1 1 0 0 0 7.09 4.17L4.533 2.56A1 1 0 0 0 3 3.406v3.196a1.001 1.001 0 0 0 1.527.85zm2.03-2.436L4 6.602V3.406l2.557 1.61zM24 12.5c0 1.93-1.57 3.5-3.5 3.5a3.503 3.503 0 0 1-3.46-3h-2.08a3.503 3.503 0 0 1-3.46 3 3.502 3.502 0 0 1-3.46-3h-.558c-.972 0-1.85-.399-2.482-1.042V17c0 1.654 1.346 3 3 3h.04c.244-1.693 1.7-3 3.46-3 1.93 0 3.5 1.57 3.5 3.5S13.43 24 11.5 24a3.502 3.502 0 0 1-3.46-3H8c-2.206 0-4-1.794-4-4V9.899A5.008 5.008 0 0 1 0 5c0-2.757 2.243-5 5-5s5 2.243 5 5a5.005 5.005 0 0 1-4.952 4.998A2.482 2.482 0 0 0 7.482 12h.558c.244-1.693 1.7-3 3.46-3a3.502 3.502 0 0 1 3.46 3h2.08a3.503 3.503 0 0 1 3.46-3c1.93 0 3.5 1.57 3.5 3.5zm-15 8c0 1.378 1.122 2.5 2.5 2.5s2.5-1.122 2.5-2.5-1.122-2.5-2.5-2.5S9 19.122 9 20.5zM5 9c2.206 0 4-1.794 4-4S7.206 1 5 1 1 2.794 1 5s1.794 4 4 4zm9 3.5c0-1.378-1.122-2.5-2.5-2.5S9 11.122 9 12.5s1.122 2.5 2.5 2.5 2.5-1.122 2.5-2.5zm9 0c0-1.378-1.122-2.5-2.5-2.5S18 11.122 18 12.5s1.122 2.5 2.5 2.5 2.5-1.122 2.5-2.5zm-13 8a.5.5 0 1 0 1 0 .5.5 0 0 0-1 0zm2 0a.5.5 0 1 0 1 0 .5.5 0 0 0-1 0zm12 0c0 1.93-1.57 3.5-3.5 3.5a3.503 3.503 0 0 1-3.46-3.002c-.007.001-.013.005-.021.005l-.506.017h-.017a.5.5 0 0 1-.016-.999l.506-.017c.018-.002.035.006.052.007A3.503 3.503 0 0 1 20.5 17c1.93 0 3.5 1.57 3.5 3.5zm-1 0c0-1.378-1.122-2.5-2.5-2.5S18 19.122 18 20.5s1.122 2.5 2.5 2.5 2.5-1.122 2.5-2.5z" },
  docker: { color: "#2496ED", d: "M20.5 5A2.5 2.5 0 0 0 18 7.5 2.5 2.5 0 0 0 15.5 5H12v2a3 3 0 0 0 3 3h1.5v1.5H15A4.5 4.5 0 0 1 10.5 7V5H4a4 4 0 0 0-4 4v6a4 4 0 0 0 4 4h11a4 4 0 0 0 4-4v-5h2a3 3 0 0 0 3-3V5Z" },
  kubernetes: { color: "#326CE5", d: "M10.204 14.35l.007.01-.999 2.413a5.171 5.171 0 0 1-2.075-2.597l2.578-.437.004.005a.44.44 0 0 1 .484.606zm-.833-2.129a.44.44 0 0 0 .173-.756l.002-.011L7.585 9.7a5.143 5.143 0 0 0-.73 3.255l2.514-.725.002-.009zm1.145-1.98a.44.44 0 0 0 .699-.337l.01-.005.15-2.62a5.144 5.144 0 0 0-3.01 1.442l2.147 1.523.004-.002zm.76 2.75l.723.349.722-.347.18-.78-.5-.623h-.804l-.5.623.179.779zm1.5-3.095a.44.44 0 0 0 .7.336l.008.003 2.134-1.513a5.188 5.188 0 0 0-2.992-1.442l.148 2.615.002.001zm10.876 5.97l-5.773 7.181a1.6 1.6 0 0 1-1.248.594l-9.261.003a1.6 1.6 0 0 1-1.247-.596l-5.776-7.18a1.583 1.583 0 0 1-.307-1.34L2.1 5.573c.108-.47.425-.864.863-1.073L11.305.513a1.606 1.606 0 0 1 1.385 0l8.345 3.985c.438.209.755.604.863 1.073l2.062 8.955c.108.47-.005.963-.308 1.34zm-3.289-2.057c-.042-.01-.103-.026-.145-.034-.174-.033-.315-.025-.479-.038-.35-.037-.638-.067-.895-.148-.105-.04-.18-.165-.216-.216l-.201-.059a6.45 6.45 0 0 0-.105-2.332 6.465 6.465 0 0 0-.936-2.163c.052-.047.15-.133.177-.159.008-.09.001-.183.094-.282.197-.185.444-.338.743-.522.142-.084.273-.137.415-.242.032-.024.076-.062.11-.089.24-.191.295-.52.123-.736-.172-.216-.506-.236-.745-.045-.034.027-.08.062-.111.088-.134.116-.217.23-.33.35-.246.25-.45.458-.673.609-.097.056-.239.037-.303.033l-.19.135a6.545 6.545 0 0 0-4.146-2.003l-.012-.223c-.065-.062-.143-.115-.163-.25-.022-.268.015-.557.057-.905.023-.163.061-.298.068-.475.001-.04-.001-.099-.001-.142 0-.306-.224-.555-.5-.555-.275 0-.499.249-.499.555l.001.014c0 .041-.002.092 0 .128.006.177.044.312.067.475.042.348.078.637.056.906a.545.545 0 0 1-.162.258l-.012.211a6.424 6.424 0 0 0-4.166 2.003 8.373 8.373 0 0 1-.18-.128c-.09.012-.18.04-.297-.029-.223-.15-.427-.358-.673-.608-.113-.12-.195-.234-.329-.349-.03-.026-.077-.062-.111-.088a.594.594 0 0 0-.348-.132.481.481 0 0 0-.398.176c-.172.216-.117.546.123.737l.007.005.104.083c.142.105.272.159.414.242.299.185.546.338.743.522.076.082.09.226.1.288l.16.143a6.462 6.462 0 0 0-1.02 4.506l-.208.06c-.055.072-.133.184-.215.217-.257.081-.546.11-.895.147-.164.014-.305.006-.48.039-.037.007-.09.02-.133.03l-.004.002-.007.002c-.295.071-.484.342-.423.608.061.267.349.429.645.365l.007-.001.01-.003.129-.029c.17-.046.294-.113.448-.172.33-.118.604-.217.87-.256.112-.009.23.069.288.101l.217-.037a6.5 6.5 0 0 0 2.88 3.596l-.09.218c.033.084.069.199.044.282-.097.252-.263.517-.452.813-.091.136-.185.242-.268.399-.02.037-.045.095-.064.134-.128.275-.034.591.213.71.248.12.556-.007.69-.282v-.002c.02-.039.046-.09.062-.127.07-.162.094-.301.144-.458.132-.332.205-.68.387-.897.05-.06.13-.082.215-.105l.113-.205a6.453 6.453 0 0 0 4.609.012l.106.192c.086.028.18.042.256.155.136.232.229.507.342.84.05.156.074.295.145.457.016.037.043.09.062.129.133.276.442.402.69.282.247-.118.341-.435.213-.71-.02-.039-.045-.096-.065-.134-.083-.156-.177-.261-.268-.398-.19-.296-.346-.541-.443-.793-.04-.13.007-.21.038-.294-.018-.022-.059-.144-.083-.202a6.499 6.499 0 0 0 2.88-3.622c.064.01.176.03.213.038.075-.05.144-.114.28-.104.266.039.54.138.87.256.154.06.277.128.448.173.036.01.088.019.13.028l.009.003.007.001c.297.064.584-.098.645-.365.06-.266-.128-.537-.423-.608zM16.4 9.701l-1.95 1.746v.005a.44.44 0 0 0 .173.757l.003.01 2.526.728a5.199 5.199 0 0 0-.108-1.674A5.208 5.208 0 0 0 16.4 9.7zm-4.013 5.325a.437.437 0 0 0-.404-.232.44.44 0 0 0-.372.233h-.002l-1.268 2.292a5.164 5.164 0 0 0 3.326.003l-1.27-2.296h-.01zm1.888-1.293a.44.44 0 0 0-.27.036.44.44 0 0 0-.214.572l-.003.004 1.01 2.438a5.15 5.15 0 0 0 2.081-2.615l-2.6-.44-.004.005z" },
} as const;

// AWS category colors: storage green, app integration pink, compute orange, analytics and
// networking purple, management pink; the account itself in AWS's dark "squid ink".
const TILES: Record<string, { color: string; glyph: ReactNode }> = {
  aws: {
    color: "#232F3E",
    glyph: <path d="M7.5 16.5h9a3.5 3.5 0 0 0 .4-6.98A5 5 0 0 0 7.3 9.1 3.75 3.75 0 0 0 7.5 16.5z" />,
  },
  s3: {
    color: "#7AA116",
    glyph: (
      <>
        <ellipse cx="12" cy="7" rx="6" ry="2.2" />
        <path d="M6 7l1.4 10.2c.2 1.2 2.2 2 4.6 2s4.4-.8 4.6-2L18 7" />
      </>
    ),
  },
  sqs: {
    color: "#E7157B",
    glyph: (
      <>
        <rect x="4" y="8" width="4" height="8" rx="1" />
        <rect x="10" y="8" width="4" height="8" rx="1" />
        <path d="M16.5 12h3.5M18 10l2 2-2 2" />
      </>
    ),
  },
  lambda: {
    color: "#ED7100",
    glyph: <path d="M7 19l4.5-9M8 5h2.2c.6 0 1.1.3 1.4.9L17 19h1.5" />,
  },
  site: {
    color: "#8C4FFF",
    glyph: (
      <>
        <circle cx="12" cy="12" r="7" />
        <path d="M5 12h14M12 5c2 2.2 2.8 4.5 2.8 7s-.8 4.8-2.8 7c-2-2.2-2.8-4.5-2.8-7S10 7.2 12 5z" />
      </>
    ),
  },
  opensearch: {
    color: "#8C4FFF",
    glyph: (
      <>
        <circle cx="10.5" cy="10.5" r="5" />
        <path d="M14.2 14.2L19 19" />
      </>
    ),
  },
  ecs: {
    color: "#ED7100",
    glyph: (
      <>
        <path d="M12 4.5l6.5 3.75v7.5L12 19.5l-6.5-3.75v-7.5z" />
        <path d="M5.5 8.25L12 12l6.5-3.75M12 12v7.5" />
      </>
    ),
  },
  cloudformation: {
    color: "#E7157B",
    glyph: (
      <>
        <path d="M12 5l7 3.5-7 3.5-7-3.5z" />
        <path d="M5 12l7 3.5 7-3.5M5 15.5l7 3.5 7-3.5" />
      </>
    ),
  },
};

// Plain line icons for actions and things that aren't a product.
const LINES: Record<string, ReactNode> = {
  sandbox: <path d="M9.5 4h5M10.5 4v5.5L5.8 17.6A1.6 1.6 0 0 0 7.2 20h9.6a1.6 1.6 0 0 0 1.4-2.4l-4.7-8.1V4M8 14h8" />,
  download: <path d="M12 4v11M7.5 10.5L12 15l4.5-4.5M5 19.5h14" />,
  repo: (
    <>
      <path d="M6 18.5V5.5A1.5 1.5 0 0 1 7.5 4H18v13H7.5A1.5 1.5 0 0 0 6 18.5zm0 0A1.5 1.5 0 0 0 7.5 20H18" />
      <path d="M9.5 8h5" />
    </>
  ),
  file: <path d="M13.5 4H8a1.5 1.5 0 0 0-1.5 1.5v13A1.5 1.5 0 0 0 8 20h8a1.5 1.5 0 0 0 1.5-1.5V8zM13.5 4v4h4" />,
  pr: (
    <>
      <circle cx="7" cy="6" r="2" />
      <circle cx="7" cy="18" r="2" />
      <circle cx="17" cy="18" r="2" />
      <path d="M7 8v8M17 16V9.5A2.5 2.5 0 0 0 14.5 7H11M12.5 5.2L11 7l1.5 1.8" />
    </>
  ),
};

export type IconName = keyof typeof BRANDS | keyof typeof TILES | keyof typeof LINES;

/**
 * An icon by name. `size` is in px. `mono` draws a brand logo in the current text color, e.g.
 * on a filled button.
 */
export function Icon({ name, size = 16, mono = false }: { name: IconName; size?: number; mono?: boolean }) {
  const common = { width: size, height: size, viewBox: "0 0 24 24", "aria-hidden": true, className: "icon" } as const;
  if (name in BRANDS) {
    const b = BRANDS[name as keyof typeof BRANDS];
    return (
      <svg {...common}>
        <path d={b.d} fill={mono ? "currentColor" : b.color} />
      </svg>
    );
  }
  if (name in TILES) {
    const t = TILES[name];
    return (
      <svg {...common}>
        <rect width="24" height="24" rx="5" fill={mono ? "currentColor" : t.color} />
        <g fill="none" stroke={mono ? "var(--icon-on, #fff)" : "#fff"} strokeWidth="1.7" strokeLinecap="round"
           strokeLinejoin="round">
          {t.glyph}
        </g>
      </svg>
    );
  }
  return (
    <svg {...common}>
      <g fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        {LINES[name]}
      </g>
    </svg>
  );
}

/** The icon for what a plan or deploy is about, from its intent. */
export function intentIcon(intent: string | undefined): IconName | null {
  switch (intent) {
    case "cicd_github_actions": return "githubactions";
    case "containerize": return "docker";
    case "deploy_lambda": return "lambda";
    case "deploy_static_site": return "site";
    case "eks_cluster": return "kubernetes";
    case "create_s3_bucket": return "s3";
    case "create_sqs_queue": return "sqs";
    case "create_opensearch": return "opensearch";
    case "list_resources":
    case "teardown": return "aws";
    default: return null;
  }
}

/** Short names for the same intents, for a label next to the icon. */
export const INTENT_NAME: Record<string, string> = {
  cicd_github_actions: "GitHub Actions",
  containerize: "Docker + ECS",
  deploy_lambda: "AWS Lambda",
  deploy_static_site: "S3 + CloudFront site",
  eks_cluster: "Amazon EKS",
  create_s3_bucket: "Amazon S3",
  create_sqs_queue: "Amazon SQS",
  create_opensearch: "Amazon OpenSearch",
  list_resources: "Your AWS account",
  teardown: "Your AWS account",
};

/** The icon for a generated file, from its path and contents. */
export function fileIcon(path: string, content: string): IconName {
  const name = path.split("/").pop() ?? path;
  if (/^\.github\/workflows\//.test(path)) return "githubactions";
  if (name === "Dockerfile" || name.endsWith(".Dockerfile") || name === ".dockerignore") return "docker";
  if (/\.ya?ml$/.test(name) && content.includes("AWSTemplateFormatVersion")) return "cloudformation";
  if (/\.ya?ml$/.test(name) && /^kind:\s/m.test(content)) return "kubernetes";
  return "file";
}
