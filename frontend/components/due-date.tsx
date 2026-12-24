/** One task's due date, and whether it is late on the TEAM's day (`today`
 *  comes from the server). `done` work is never late. */
export function DueDate({ due, today, done = false }: { due: string; today: string; done?: boolean }) {
  const overdue = !done && due < today;
  return (
    <span className={overdue ? "text-weld" : ""}>
      due {due}
      {overdue ? " · overdue" : ""}
    </span>
  );
}
