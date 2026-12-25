import { useTitle } from "../lib/router";

export default function Board() {
  useTitle("Board");
  return (
    <div className="page">
      <header className="page-head"><div><h1>Board</h1></div></header>
    </div>
  );
}
