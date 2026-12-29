// Server entry for build-time prerendering (browserless SSG). Vite SSR-builds
// this to dist-server/, then prerender.js calls render() + getRoutes() to write
// a real static HTML file per public route. The dynamic, auth-gated Dashboard is
// deliberately NOT prerendered — only the public, indexable pages are.
import { renderToString } from "react-dom/server";
import { StaticRouter, Routes, Route } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import Landing from "./pages/Landing.jsx";
import Docs from "./pages/Docs.jsx";
import Blog from "./pages/Blog.jsx";
import BlogPost from "./pages/BlogPost.jsx";
import { PostsProvider } from "./posts/context.jsx";
import { HIKMAH_ORG, KOYRACLOUD_ORG, SOFTWARE_APPLICATION } from "./seoEntities.js";
import { LANDING_FAQ } from "./landingFaq.js";

// The prerenderer loads the (Payload + file) post list once and builds pages,
// sitemap and feed from that same list.
export { loadPosts } from "./posts/source.js";

const SITE = "https://koyracloud.com";
const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

export function render(url, posts) {
  return renderToString(
    <PostsProvider value={posts}>
    <QueryClientProvider client={queryClient}>
      <StaticRouter location={url}>
        <Routes>
          <Route path="/" element={<Landing />} />
          <Route path="/docs" element={<Docs />} />
          <Route path="/blog" element={<Blog />} />
          <Route path="/blog/:slug" element={<BlogPost />} />
        </Routes>
      </StaticRouter>
    </QueryClientProvider>
    </PostsProvider>
  );
}

// Per-route <head> data the prerenderer injects into the static HTML, so crawlers
// and AI agents see correct titles/descriptions/canonicals/structured data without
// running JavaScript.
export function getRoutes(POSTS) {
  const staticRoutes = [
    {
      path: "/",
      // Keep in step with the <title> and description in web/index.html.
      title: "koyracloud: self-hosted PaaS for Docker Swarm, open source",
      description:
        "koyracloud is an open-source, self-hosted PaaS for Docker Swarm. Connect a git repo: it builds an image and runs it behind HTTPS, with secrets, workers and cron.",
      canonical: `${SITE}/`,
      // The FAQ is the same list Landing.jsx renders, so the markup matches the page.
      jsonLd: [
        SOFTWARE_APPLICATION,
        {
          "@context": "https://schema.org",
          "@type": "FAQPage",
          mainEntity: LANDING_FAQ.map((f) => ({ "@type": "Question", name: f.q,
            acceptedAnswer: { "@type": "Answer", text: f.a } })),
        },
      ],
    },
    {
      path: "/docs",
      title: "koyracloud docs: deploy a repo with .paas/app.yaml",
      description:
        "How to deploy on koyracloud: the .paas/app.yaml manifest, runtimes, build and start commands, secrets, persistent storage, custom domains, workers and cron.",
      canonical: `${SITE}/docs`,
    },
    {
      path: "/blog",
      title: "koyracloud blog: self-hosting apps on Docker Swarm",
      description:
        "Notes on self-hosting a PaaS on Docker Swarm: push-to-deploy, custom domains, background workers, and moving apps off Vercel and Heroku onto your own hardware.",
      canonical: `${SITE}/blog`,
      jsonLd: {
        "@context": "https://schema.org",
        "@type": "Blog",
        name: "koyracloud blog",
        url: `${SITE}/blog`,
        description:
          "Self-hosting, Docker Swarm, and the boring plumbing of shipping apps to your own hardware.",
        blogPost: POSTS.map((p) => ({
          "@type": "BlogPosting",
          headline: p.title,
          description: p.description,
          datePublished: p.date,
          dateModified: p.updated || p.date,
          url: `${SITE}/blog/${p.slug}`,
        })),
      },
    },
  ];

  const postRoutes = POSTS.map((p) => ({
    path: `/blog/${p.slug}`,
    title: p.metaTitle || `${p.title} — koyracloud`,
    description: p.metaDescription || p.description,
    canonical: `${SITE}/blog/${p.slug}`,
    ogType: "article",
    jsonLd: [
      {
        "@context": "https://schema.org",
        "@type": "BlogPosting",
        headline: p.title,
        description: p.description,
        datePublished: p.date,
        dateModified: p.updated || p.date,
        author: p.author ? { "@type": "Person", name: p.author } : HIKMAH_ORG,
        publisher: KOYRACLOUD_ORG,
        mainEntityOfPage: `${SITE}/blog/${p.slug}`,
        url: `${SITE}/blog/${p.slug}`,
        image: `${SITE}/og.png`,
        inLanguage: "en",
      },
      ...(p.faq ? [{
        "@context": "https://schema.org",
        "@type": "FAQPage",
        mainEntity: p.faq.map((f) => ({ "@type": "Question", name: f.question,
          acceptedAnswer: { "@type": "Answer", text: f.answer } })),
      }] : []),
      {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        itemListElement: [
          { "@type": "ListItem", position: 1, name: "Home", item: `${SITE}/` },
          { "@type": "ListItem", position: 2, name: "Blog", item: `${SITE}/blog` },
          { "@type": "ListItem", position: 3, name: p.title, item: `${SITE}/blog/${p.slug}` },
        ],
      },
    ],
  }));

  return [...staticRoutes, ...postRoutes];
}
