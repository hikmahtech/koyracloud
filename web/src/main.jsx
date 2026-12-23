import React, { Suspense, lazy, useEffect } from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, Routes, Route, useLocation, useNavigationType } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import "./index.css";
import Dashboard from "./App.jsx";
import Docs from "./pages/Docs.jsx";
import { PostsProvider, readEmbeddedPosts } from "./posts/context.jsx";
import Blog from "./pages/Blog.jsx";
// Code-split: react-markdown only loads when a post page is opened, keeping it
// out of the landing/index bundle.
const BlogPost = lazy(() => import("./pages/BlogPost.jsx"));

const queryClient = new QueryClient({
  defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
});

// A link to another page opens it at the top; the router alone keeps the old
// scroll position. Back/forward (POP) and links to a section are left alone.
function ScrollToTop() {
  const { pathname, hash } = useLocation();
  const type = useNavigationType();
  useEffect(() => {
    if (type !== "POP" && !hash) window.scrollTo(0, 0);
  }, [pathname]);
  return null;
}

ReactDOM.createRoot(document.getElementById("root")).render(
  <React.StrictMode>
    <PostsProvider value={readEmbeddedPosts()}>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ScrollToTop />
        <Routes>
          <Route path="/docs" element={<Docs />} />
          <Route path="/blog" element={<Blog />} />
          <Route path="/blog/:slug" element={
            <Suspense fallback={<div className="grid-bg min-h-screen" />}><BlogPost /></Suspense>
          } />
          <Route path="/*" element={<Dashboard />} />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
    </PostsProvider>
  </React.StrictMode>
);
